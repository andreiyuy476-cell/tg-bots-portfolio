"""shop_bot — a small online store inside Telegram.

Catalog with categories and product cards, a cart with +/- buttons, checkout
(name, phone, delivery address). The admin receives every order with status
buttons (Confirmed / Shipped / Cancelled); the client is notified of each change.

Run:  python shop_bot/bot.py
"""
import asyncio
import json
import logging
import os
import re
import sys
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

import db

# ---------------------------------------------------------------------------
# Settings (tokens come from the .env file in the project root)
# ---------------------------------------------------------------------------
load_dotenv(Path(__file__).resolve().parent.parent / ".env")
TOKEN = os.getenv("SHOP_BOT_TOKEN", "").strip()
_admin = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(_admin) if _admin.isdigit() else 0
# Link to the shop Mini App (docs/shop on GitHub Pages). Empty = chat-only shop.
WEBAPP_URL = os.getenv("SHOP_WEBAPP_URL", "").strip()

STORE_NAME = "Urban Style Store"

BTN_CATALOG = "🛍 Catalog"
BTN_SHOP_APP = "✨ Open the store"
BTN_CART = "🛒 Cart"
BTN_ORDERS = "📦 My orders"
BTN_CANCEL = "❌ Cancel"

STATUSES = {
    "new": "🆕 New",
    "confirmed": "✅ Confirmed",
    "shipped": "🚚 Shipped",
    "cancelled": "❌ Cancelled",
}
# What the client reads when the admin changes the status
STATUS_MESSAGES = {
    "confirmed": "✅ Your order #{id} is <b>confirmed</b>! We're preparing it now.",
    "shipped": "🚚 Your order #{id} has been <b>shipped</b>! It's on the way.",
    "cancelled": "❌ Your order #{id} was <b>cancelled</b>. Contact us if you have questions.",
}

PHONE_RE = re.compile(r"^\+?[\d\s\-()]{7,20}$")

router = Router()


class Checkout(StatesGroup):
    name = State()
    phone = State()
    address = State()
    confirm = State()


# ---------------------------------------------------------------------------
# Helpers & keyboards
# ---------------------------------------------------------------------------
def money(cents: int) -> str:
    return f"${cents / 100:.2f}"


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=(
            [[KeyboardButton(text=BTN_SHOP_APP, web_app=WebAppInfo(url=WEBAPP_URL))]] if WEBAPP_URL else []
        ) + [
            [KeyboardButton(text=BTN_CATALOG), KeyboardButton(text=BTN_CART)],
            [KeyboardButton(text=BTN_ORDERS)],
        ],
        resize_keyboard=True,
    )


def cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True)


def phone_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Share my contact", request_contact=True)],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
    )


async def safe_edit(message: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit a message, ignoring the harmless 'message is not modified' error."""
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


async def categories_view() -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    for c in await db.categories():
        kb.button(text=c["title"], callback_data=f"cat:{c['id']}")
    kb.adjust(1)
    return f"🛍 <b>{STORE_NAME}</b>\n\nChoose a category:", kb.as_markup()


async def cart_view(user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    """Cart text + keyboard with ➖ / ➕ for every item."""
    items = await db.cart_items(user_id)
    if not items:
        kb = InlineKeyboardBuilder()
        kb.button(text="🛍 Go to catalog", callback_data="catalog")
        return "🛒 Your cart is empty.", kb.as_markup()

    lines = ["🛒 <b>Your cart</b>\n"]
    kb = InlineKeyboardBuilder()
    total = 0
    for i in items:
        subtotal = i["price_cents"] * i["qty"]
        total += subtotal
        lines.append(f"• {escape(i['name'])} — {i['qty']} × {money(i['price_cents'])} = <b>{money(subtotal)}</b>")
        kb.row(
            InlineKeyboardButton(text="➖", callback_data=f"dec:{i['id']}"),
            InlineKeyboardButton(text=f"{i['name']} × {i['qty']}", callback_data="noop"),
            InlineKeyboardButton(text="➕", callback_data=f"inc:{i['id']}"),
        )
    lines.append(f"\nTotal: <b>{money(total)}</b>")
    kb.row(
        InlineKeyboardButton(text="🗑 Clear", callback_data="clear"),
        InlineKeyboardButton(text="✅ Checkout", callback_data="checkout"),
    )
    return "\n".join(lines), kb.as_markup()


async def order_text(order_id: int) -> str:
    """Full order description (used for the admin and in the confirmation)."""
    o = await db.order(order_id)
    items = await db.order_items(order_id)
    lines = [f"📦 <b>Order #{o['id']}</b> — {STATUSES[o['status']]}\n"]
    for i in items:
        lines.append(f"• {escape(i['product_name'])} — {i['qty']} × {money(i['price_cents'])}")
    lines += [
        f"\nTotal: <b>{money(o['total_cents'])}</b>",
        f"\n👤 {escape(o['name'])}",
        f"📱 {escape(o['phone'])}",
        f"🏠 {escape(o['address'])}",
    ]
    return "\n".join(lines)


def admin_status_kb(order_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Confirmed", callback_data=f"st:{order_id}:confirmed")
    kb.button(text="🚚 Shipped", callback_data=f"st:{order_id}:shipped")
    kb.button(text="❌ Cancelled", callback_data=f"st:{order_id}:cancelled")
    kb.adjust(3)
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        f"👋 Welcome to <b>{STORE_NAME}</b>!\n\n"
        "Browse the catalog, add items to your cart and order in a minute.",
        reply_markup=main_menu(),
    )


@router.message(F.text == BTN_CANCEL)
async def cancel_any(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Checkout cancelled. Your cart is saved.", reply_markup=main_menu())


@router.message(F.text == BTN_CATALOG)
async def show_catalog(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, markup = await categories_view()
    await message.answer(text, reply_markup=markup)


@router.message(F.text == BTN_CART)
async def show_cart(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, markup = await cart_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.message(F.text == BTN_ORDERS)
async def show_orders(message: Message, state: FSMContext) -> None:
    await state.clear()
    orders = await db.user_orders(message.from_user.id)
    if not orders:
        await message.answer("You have no orders yet.")
        return
    lines = ["📦 <b>Your orders</b>\n"]
    for o in orders:
        items = await db.order_items(o["id"])
        names = ", ".join(f"{escape(i['product_name'])} ×{i['qty']}" for i in items)
        lines.append(f"<b>#{o['id']}</b> · {money(o['total_cents'])} · {STATUSES[o['status']]}\n{names}\n")
    await message.answer("\n".join(lines))


# ---------------------------------------------------------------------------
# Catalog: categories -> products -> product card
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "catalog")
async def cb_catalog(call: CallbackQuery) -> None:
    text, markup = await categories_view()
    await safe_edit(call.message, text, markup)
    await call.answer()


@router.callback_query(F.data.startswith("cat:"))
async def cb_category(call: CallbackQuery) -> None:
    category_id = int(call.data.split(":")[1])
    kb = InlineKeyboardBuilder()
    for p in await db.products_in(category_id):
        kb.button(text=f"{p['name']} — {money(p['price_cents'])}", callback_data=f"prod:{p['id']}")
    kb.adjust(1)
    kb.row(InlineKeyboardButton(text="⬅️ Back to categories", callback_data="catalog"))
    await safe_edit(call.message, "Choose a product:", kb.as_markup())
    await call.answer()


@router.callback_query(F.data.startswith("prod:"))
async def cb_product(call: CallbackQuery) -> None:
    p = await db.product(int(call.data.split(":")[1]))
    if p is None:
        await call.answer("Product not found", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🛒 Add to cart", callback_data=f"add:{p['id']}")
    kb.button(text="⬅️ Back", callback_data=f"cat:{p['category_id']}")
    kb.button(text="🛒 Go to cart", callback_data="cart")
    kb.adjust(1, 2)
    await safe_edit(
        call.message,
        f"<b>{escape(p['name'])}</b>\n\n{escape(p['description'])}\n\nPrice: <b>{money(p['price_cents'])}</b>",
        kb.as_markup(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("add:"))
async def cb_add(call: CallbackQuery) -> None:
    qty = await db.cart_change(call.from_user.id, int(call.data.split(":")[1]), +1)
    await call.answer(f"Added to cart ✅ (now {qty} pcs)")


# ---------------------------------------------------------------------------
# Cart: + / − / clear
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "cart")
async def cb_cart(call: CallbackQuery) -> None:
    text, markup = await cart_view(call.from_user.id)
    await safe_edit(call.message, text, markup)
    await call.answer()


@router.callback_query(F.data.startswith("inc:") | F.data.startswith("dec:"))
async def cb_change_qty(call: CallbackQuery) -> None:
    action, product_id = call.data.split(":")
    await db.cart_change(call.from_user.id, int(product_id), +1 if action == "inc" else -1)
    text, markup = await cart_view(call.from_user.id)
    await safe_edit(call.message, text, markup)
    await call.answer()


@router.callback_query(F.data == "clear")
async def cb_clear(call: CallbackQuery) -> None:
    await db.cart_clear(call.from_user.id)
    text, markup = await cart_view(call.from_user.id)
    await safe_edit(call.message, text, markup)
    await call.answer("Cart cleared")


@router.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


# ---------------------------------------------------------------------------
# Checkout: name -> phone -> address -> confirm
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "checkout")
async def cb_checkout(call: CallbackQuery, state: FSMContext) -> None:
    if not await db.cart_items(call.from_user.id):
        await call.answer("Your cart is empty", show_alert=True)
        return
    await state.set_state(Checkout.name)
    await call.message.answer("Let's place your order! What's your name?", reply_markup=cancel_kb())
    await call.answer()


@router.message(Checkout.name)
async def get_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not 2 <= len(name) <= 50:
        await message.answer("Please type your name (2–50 characters).")
        return
    await state.update_data(name=name)
    await state.set_state(Checkout.phone)
    await message.answer(
        "Share your phone number — tap the button below 👇\n(or type it, e.g. +1 555 123 4567)",
        reply_markup=phone_kb(),
    )


@router.message(Checkout.phone)
async def get_phone(message: Message, state: FSMContext) -> None:
    if message.contact:
        phone = message.contact.phone_number
    elif message.text and PHONE_RE.match(message.text.strip()):
        phone = message.text.strip()
    else:
        await message.answer("Please tap <b>📱 Share my contact</b> or type a valid phone number.")
        return
    await state.update_data(phone=phone)
    await state.set_state(Checkout.address)
    await message.answer(
        "Delivery address? (city, street, house, apartment)", reply_markup=cancel_kb()
    )


@router.message(Checkout.address)
async def get_address(message: Message, state: FSMContext) -> None:
    address = (message.text or "").strip()
    if not 5 <= len(address) <= 200:
        await message.answer("Please type the full delivery address.")
        return
    await state.update_data(address=address)
    await state.set_state(Checkout.confirm)

    data = await state.get_data()
    cart_text, _ = await cart_view(message.from_user.id)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Place order", callback_data="order:confirm")
    kb.button(text="❌ Cancel", callback_data="order:cancel")
    await message.answer(
        f"{cart_text}\n\n👤 {escape(data['name'])}\n📱 {escape(data['phone'])}\n🏠 {escape(address)}\n\n"
        "Everything correct?",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(Checkout.confirm, F.data == "order:cancel")
async def cb_order_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await safe_edit(call.message, "Checkout cancelled. Your cart is saved.")
    await call.message.answer("What would you like to do?", reply_markup=main_menu())
    await call.answer()


@router.callback_query(Checkout.confirm, F.data == "order:confirm")
async def cb_order_confirm(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    await state.clear()  # clearing first protects against a double click
    order_id = await db.create_order(call.from_user.id, data["name"], data["phone"], data["address"])
    if order_id is None:
        await call.answer("Your cart is empty", show_alert=True)
        return

    text = await order_text(order_id)
    await safe_edit(call.message, f"🎉 <b>Thank you! Your order is placed.</b>\n\n{text}")
    await call.message.answer(
        "We'll send you a message here when the status changes.", reply_markup=main_menu()
    )
    await call.answer()

    if ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, f"🔔 <b>New order!</b>\n\n{text}", reply_markup=admin_status_kb(order_id))
        except TelegramAPIError as e:
            logging.warning("Could not notify admin: %s", e)


# Pressed an old "Place order" button after the checkout was finished/cancelled
@router.callback_query(F.data.startswith("order:"))
async def cb_order_stale(call: CallbackQuery) -> None:
    await call.answer("This checkout is no longer active.", show_alert=True)


# ---------------------------------------------------------------------------
# Admin: change order status
# ---------------------------------------------------------------------------
@router.callback_query(F.data.startswith("st:"))
async def cb_set_status(call: CallbackQuery, bot: Bot) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("Admins only", show_alert=True)
        return
    _, order_id, status = call.data.split(":")
    order_id = int(order_id)
    o = await db.order(order_id)
    if o is None or status not in STATUS_MESSAGES:
        await call.answer("Order not found", show_alert=True)
        return
    if o["status"] == status:
        await call.answer(f"Already {STATUSES[status]}")
        return

    await db.set_status(order_id, status)
    await safe_edit(call.message, await order_text(order_id), admin_status_kb(order_id))
    await call.answer(f"Status: {STATUSES[status]}")
    try:
        await bot.send_message(o["user_id"], STATUS_MESSAGES[status].format(id=order_id))
    except TelegramAPIError as e:
        logging.warning("Could not notify client: %s", e)


# ---------------------------------------------------------------------------
# Order sent from the Mini App (tg.sendData). Prices are re-checked from the DB.
# ---------------------------------------------------------------------------
@router.message(F.web_app_data)
async def order_from_webapp(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    try:
        data = json.loads(message.web_app_data.data)
        items = [(int(pid), int(qty)) for pid, qty in data["items"]][:50]
        name = str(data["name"]).strip()
        phone = str(data["phone"]).strip()
        address = str(data["address"]).strip()
    except (ValueError, KeyError, TypeError):
        await message.answer("Sorry, the order could not be read. Please try again.", reply_markup=main_menu())
        return
    if not (2 <= len(name) <= 50 and PHONE_RE.match(phone) and 5 <= len(address) <= 200):
        await message.answer("Please check your name, phone and address and try again.", reply_markup=main_menu())
        return

    order_id = await db.create_order_from_items(message.from_user.id, items, name, phone, address)
    if order_id is None:
        await message.answer("Your cart was empty — nothing to order.", reply_markup=main_menu())
        return

    text = await order_text(order_id)
    await message.answer(
        f"🎉 <b>Thank you! Your order is placed.</b>\n\n{text}\n\nWe'll message you here when the status changes.",
        reply_markup=main_menu(),
    )
    if ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, f"🔔 <b>New order (Mini App)!</b>\n\n{text}", reply_markup=admin_status_kb(order_id))
        except TelegramAPIError as e:
            logging.warning("Could not notify admin: %s", e)


@router.message()
async def fallback(message: Message) -> None:
    await message.answer("Please use the menu buttons below 👇", reply_markup=main_menu())


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TOKEN or TOKEN.startswith("PASTE"):
        sys.exit("SHOP_BOT_TOKEN is not set. Put your token into the .env file.")
    if not ADMIN_ID:
        logging.warning("ADMIN_ID is not set in .env — orders won't be sent to the admin.")

    await db.init_db()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands([BotCommand(command="start", description="Main menu")])
    me = await bot.get_me()
    logging.info("shop_bot started as @%s", me.username)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
