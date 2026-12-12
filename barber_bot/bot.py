"""barber_bot — online booking for a barbershop.

Flow: service -> day (7 days ahead) -> free time (10:00-19:00) -> name -> phone.
Clients can see and cancel their bookings. The admin gets a message about every
booking and cancellation and can see the schedule with /admin.

Run:  python barber_bot/bot.py
"""
import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart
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
TOKEN = os.getenv("BARBER_BOT_TOKEN", "").strip()
_admin = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(_admin) if _admin.isdigit() else 0
# Public https link to the Mini App (docs/barber/index.html). Empty = classic chat booking only.
WEBAPP_URL = os.getenv("BARBER_WEBAPP_URL", "").strip()

SHOP_NAME = "Sharp Cut Barbershop"
OPEN_HOUR, CLOSE_HOUR = 10, 19  # slots start every hour from 10:00, last one at 18:00
DAYS_AHEAD = 7


@dataclass(frozen=True)
class Service:
    name: str
    price: int  # USD
    minutes: int


SERVICES: dict[int, Service] = {
    1: Service("Classic haircut", 25, 45),
    2: Service("Beard trim", 15, 30),
    3: Service("Haircut + beard", 35, 60),
    4: Service("Kids haircut", 18, 30),
    5: Service("Hot towel shave", 20, 30),
}

# Main menu button texts
BTN_BOOK = "✂️ Book an appointment"
BTN_SERVICES = "💈 Services & prices"
BTN_MY = "📅 My bookings"
BTN_CANCEL = "❌ Cancel"

PHONE_RE = re.compile(r"^\+?[\d\s\-()]{7,20}$")

router = Router()


class Booking(StatesGroup):
    """Steps where we wait for the client to type something."""
    name = State()
    phone = State()


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------
async def main_menu() -> ReplyKeyboardMarkup:
    """Main menu. With a Mini App, the Book button opens it and passes taken slots in the link."""
    if WEBAPP_URL:
        today = date.today()
        rows = await db.schedule(today.isoformat(), (today + timedelta(days=DAYS_AHEAD - 1)).isoformat())
        busy = ",".join(f"{r['day']}T{r['time'][:2]}" for r in rows)
        book = KeyboardButton(text=BTN_BOOK, web_app=WebAppInfo(url=f"{WEBAPP_URL}?busy={busy}"))
    else:
        book = KeyboardButton(text=BTN_BOOK)
    return ReplyKeyboardMarkup(
        keyboard=[
            [book],
            [KeyboardButton(text=BTN_SERVICES), KeyboardButton(text=BTN_MY)],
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


def services_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for sid, s in SERVICES.items():
        kb.button(text=f"{s.name} — ${s.price}", callback_data=f"svc:{sid}")
    kb.adjust(1)
    return kb.as_markup()


def day_label(d: date) -> str:
    today = date.today()
    if d == today:
        return "Today"
    if d == today + timedelta(days=1):
        return "Tomorrow"
    return d.strftime("%a, %d %b")


def days_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i in range(DAYS_AHEAD):
        d = date.today() + timedelta(days=i)
        kb.button(text=day_label(d), callback_data=f"day:{d.isoformat()}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="⬅️ Back", callback_data="back:services"))
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def fmt_day(day_iso: str) -> str:
    return date.fromisoformat(day_iso).strftime("%a, %d %b")


async def free_slots(day: date) -> list[str]:
    """Hourly slots for a day minus booked ones (and minus past hours for today)."""
    busy = await db.busy_times(day.isoformat())
    now = datetime.now()
    slots = []
    for hour in range(OPEN_HOUR, CLOSE_HOUR):
        t = f"{hour:02d}:00"
        if t in busy:
            continue
        if day == now.date() and hour <= now.hour:
            continue
        slots.append(t)
    return slots


async def notify_admin(bot: Bot, text: str) -> None:
    """Send a message to the admin. The admin must press /start in the bot once."""
    if not ADMIN_ID:
        return
    try:
        await bot.send_message(ADMIN_ID, text)
    except TelegramAPIError as e:
        logging.warning("Could not notify admin: %s", e)


async def safe_edit(message: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit a message, ignoring the harmless 'message is not modified' error."""
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


async def my_bookings_view(user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = await db.user_bookings(user_id, date.today().isoformat())
    if not rows:
        return "You have no upcoming bookings.\nTap <b>✂️ Book an appointment</b> to make one.", None
    lines = ["📅 <b>Your bookings</b>\n"]
    kb = InlineKeyboardBuilder()
    for r in rows:
        s = SERVICES[r["service_id"]]
        lines.append(f"<b>#{r['id']}</b> · {fmt_day(r['day'])} at <b>{r['time']}</b> — {s.name} (${s.price})")
        kb.button(text=f"❌ Cancel #{r['id']}", callback_data=f"cancel:{r['id']}")
    kb.adjust(2)
    return "\n".join(lines), kb.as_markup()


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        f"👋 Welcome to <b>{SHOP_NAME}</b>!\n\n"
        "Book a haircut in a few taps — choose a service, a day and a free time.",
        reply_markup=await main_menu(),
    )


@router.message(F.text == BTN_CANCEL)
async def cancel_any(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Cancelled. What would you like to do?", reply_markup=await main_menu())


@router.message(F.text == BTN_SERVICES)
async def show_services(message: Message, state: FSMContext) -> None:
    await state.clear()
    lines = [f"• {s.name} — <b>${s.price}</b> ({s.minutes} min)" for s in SERVICES.values()]
    await message.answer(
        "💈 <b>Services & prices</b>\n\n" + "\n".join(lines)
        + f"\n\n🕙 Open daily {OPEN_HOUR}:00–{CLOSE_HOUR}:00",
        reply_markup=await main_menu(),
    )


@router.message(F.text == BTN_MY)
async def show_my_bookings(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, markup = await my_bookings_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


# ---------------------------------------------------------------------------
# Booking: service -> day -> time
# ---------------------------------------------------------------------------
@router.message(F.text == BTN_BOOK)
async def start_booking(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Choose a service:", reply_markup=services_kb())


@router.callback_query(F.data == "back:services")
async def back_to_services(call: CallbackQuery) -> None:
    await safe_edit(call.message, "Choose a service:", services_kb())
    await call.answer()


@router.callback_query(F.data.startswith("svc:"))
async def pick_service(call: CallbackQuery, state: FSMContext) -> None:
    sid = int(call.data.split(":")[1])
    if sid not in SERVICES:
        await call.answer("Unknown service", show_alert=True)
        return
    await state.set_state(None)
    await state.update_data(service_id=sid)
    s = SERVICES[sid]
    await safe_edit(call.message, f"✂️ <b>{s.name}</b> — ${s.price}\n\nChoose a day:", days_kb())
    await call.answer()


@router.callback_query(F.data.startswith("day:") | (F.data == "back:days"))
async def pick_day(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if "service_id" not in data:
        await safe_edit(call.message, "Session expired. Choose a service:", services_kb())
        await call.answer()
        return
    if call.data == "back:days":
        s = SERVICES[data["service_id"]]
        await safe_edit(call.message, f"✂️ <b>{s.name}</b> — ${s.price}\n\nChoose a day:", days_kb())
        await call.answer()
        return

    day = date.fromisoformat(call.data.split(":", 1)[1])
    await state.update_data(day=day.isoformat())
    slots = await free_slots(day)

    kb = InlineKeyboardBuilder()
    for t in slots:
        kb.button(text=t, callback_data=f"time:{t}")
    kb.adjust(3)
    kb.row(InlineKeyboardButton(text="⬅️ Back", callback_data="back:days"))

    if slots:
        text = f"📅 <b>{day_label(day)}</b>\n\nChoose a free time:"
    else:
        text = f"😔 No free time on <b>{day_label(day)}</b>. Please choose another day."
    await safe_edit(call.message, text, kb.as_markup())
    await call.answer()


@router.callback_query(F.data.startswith("time:"))
async def pick_time(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if "service_id" not in data or "day" not in data:
        await safe_edit(call.message, "Session expired. Choose a service:", services_kb())
        await call.answer()
        return
    t = call.data.split(":", 1)[1]
    await state.update_data(time=t)
    await state.set_state(Booking.name)
    s = SERVICES[data["service_id"]]
    await safe_edit(
        call.message,
        f"✂️ <b>{s.name}</b> — ${s.price}\n📅 {fmt_day(data['day'])} at <b>{t}</b>",
    )
    await call.message.answer("Almost done! What's your name?", reply_markup=cancel_kb())
    await call.answer()


# ---------------------------------------------------------------------------
# Booking: name -> phone -> save
# ---------------------------------------------------------------------------
@router.message(Booking.name)
async def get_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not 2 <= len(name) <= 50:
        await message.answer("Please type your name (2–50 characters).")
        return
    await state.update_data(name=name)
    await state.set_state(Booking.phone)
    await message.answer(
        "Thanks! Now share your phone number — tap the button below 👇\n(or type it, e.g. +1 555 123 4567)",
        reply_markup=phone_kb(),
    )


@router.message(Booking.phone)
async def get_phone(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.contact:
        phone = message.contact.phone_number
    elif message.text and PHONE_RE.match(message.text.strip()):
        phone = message.text.strip()
    else:
        await message.answer("Please tap <b>📱 Share my contact</b> or type a valid phone number.")
        return

    data = await state.get_data()
    await state.clear()
    booking_id = await db.create_booking(
        message.from_user.id, data["service_id"], data["day"], data["time"], data["name"], phone
    )
    if booking_id is None:
        await message.answer(
            "😔 Sorry, this time was just taken by someone else. Please choose another time.",
            reply_markup=await main_menu(),
        )
        return

    s = SERVICES[data["service_id"]]
    when = f"{fmt_day(data['day'])} at {data['time']}"
    await message.answer(
        f"✅ <b>You're booked!</b>\n\n"
        f"Service: {s.name} (${s.price})\nWhen: <b>{when}</b>\nName: {escape(data['name'])}\n\n"
        "See or cancel it any time in <b>📅 My bookings</b>.",
        reply_markup=await main_menu(),
    )
    await notify_admin(
        bot,
        f"🆕 <b>New booking #{booking_id}</b>\n\n"
        f"Service: {s.name} (${s.price})\nWhen: <b>{when}</b>\n"
        f"Client: {escape(data['name'])}\nPhone: {escape(phone)}",
    )


# ---------------------------------------------------------------------------
# Cancel a booking
# ---------------------------------------------------------------------------
@router.callback_query(F.data.startswith("cancel:"))
async def cancel_booking(call: CallbackQuery, bot: Bot) -> None:
    booking_id = int(call.data.split(":")[1])
    row = await db.cancel_booking(booking_id, call.from_user.id)
    if row is None:
        await call.answer("This booking is already cancelled.", show_alert=True)
    else:
        await call.answer("Booking cancelled ✅")
        s = SERVICES[row["service_id"]]
        await notify_admin(
            bot,
            f"❌ <b>Booking #{row['id']} cancelled</b>\n\n"
            f"Service: {s.name}\nWhen: {fmt_day(row['day'])} at {row['time']}\n"
            f"Client: {escape(row['name'])}\nPhone: {escape(row['phone'])}",
        )
    text, markup = await my_bookings_view(call.from_user.id)
    await safe_edit(call.message, text, markup)


# ---------------------------------------------------------------------------
# Admin: /admin shows the schedule for the next 7 days
# ---------------------------------------------------------------------------
@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if message.from_user.id != ADMIN_ID:
        await message.answer("⛔ This command is for the barbershop admin only.")
        return
    today = date.today()
    rows = await db.schedule(today.isoformat(), (today + timedelta(days=DAYS_AHEAD - 1)).isoformat())
    if not rows:
        await message.answer("🗓 No bookings for the next 7 days yet.")
        return

    lines = ["🗓 <b>Schedule for the next 7 days</b>"]
    current_day = None
    for r in rows:
        if r["day"] != current_day:
            current_day = r["day"]
            lines.append(f"\n<b>{fmt_day(current_day)}</b>")
        s = SERVICES[r["service_id"]]
        lines.append(f"{r['time']} — {s.name} · {escape(r['barber'])} · {escape(r['name'])} · {escape(r['phone'])}")

    # Telegram limits one message to 4096 characters, so send in chunks if needed.
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 3800:
            await message.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    await message.answer(chunk)


@router.message(F.web_app_data)
async def booking_from_webapp(message: Message, state: FSMContext, bot: Bot) -> None:
    """The Mini App sends JSON: service_id, day, time, name, phone. We re-check everything."""
    await state.clear()
    try:
        data = json.loads(message.web_app_data.data)
        sid, day_iso, t = int(data["service_id"]), str(data["day"]), str(data["time"])
        name, phone = str(data["name"]).strip(), str(data["phone"]).strip()
        barber = str(data.get("barber") or "Any")[:30]
        day = date.fromisoformat(day_iso)
    except (ValueError, KeyError, TypeError):
        await message.answer("Something went wrong with the form. Please try again.", reply_markup=await main_menu())
        return

    in_range = date.today() <= day < date.today() + timedelta(days=DAYS_AHEAD)
    if (sid not in SERVICES or not in_range or t not in await free_slots(day)
            or not 2 <= len(name) <= 50 or not PHONE_RE.match(phone)):
        await message.answer(
            "😔 This time is no longer available. Please open the booking again and choose another one.",
            reply_markup=await main_menu(),
        )
        return

    booking_id = await db.create_booking(message.from_user.id, sid, day_iso, t, name, phone, barber)
    if booking_id is None:
        await message.answer("😔 Sorry, this time was just taken. Please choose another one.",
                             reply_markup=await main_menu())
        return

    s = SERVICES[sid]
    when = f"{fmt_day(day_iso)} at {t}"
    await message.answer(
        f"✅ <b>You're booked!</b>\n\nService: {s.name} (${s.price})\nWhen: <b>{when}</b>\n"
        f"Barber: {escape(barber)}\nName: {escape(name)}\n\nSee or cancel it any time in <b>📅 My bookings</b>.",
        reply_markup=await main_menu(),
    )
    await notify_admin(
        bot,
        f"🆕 <b>New booking #{booking_id}</b>\n\nService: {s.name} (${s.price})\nWhen: <b>{when}</b>\n"
        f"Barber: {escape(barber)}\nClient: {escape(name)}\nPhone: {escape(phone)}",
    )


@router.message()
async def fallback(message: Message) -> None:
    await message.answer("Please use the menu buttons below 👇", reply_markup=await main_menu())


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TOKEN or TOKEN.startswith("PASTE"):
        sys.exit("BARBER_BOT_TOKEN is not set. Put your token into the .env file.")
    if not ADMIN_ID:
        logging.warning("ADMIN_ID is not set in .env — admin notifications are off.")

    await db.init_db()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="start", description="Main menu"),
        BotCommand(command="admin", description="Schedule (admin only)"),
    ])
    me = await bot.get_me()
    logging.info("barber_bot started as @%s", me.username)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
