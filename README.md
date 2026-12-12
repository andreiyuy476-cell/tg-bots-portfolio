# Telegram Bots Portfolio (Python · aiogram 3 · SQLite)

Two production-style demo bots.

## barber_bot — online booking for a barbershop
- Services & prices list
- Booking flow: service → day (7 days ahead) → free time (10:00–19:00, taken slots are hidden) → name → phone (one-tap "Share contact")
- "My bookings" with one-tap cancellation
- Admin gets instant notifications about new bookings and cancellations
- `/admin` — schedule for the next 7 days
- Double booking of the same slot is impossible (enforced by the database)

## shop_bot — online store in Telegram
- Catalog with categories and product cards
- Cart with ➕ / ➖ buttons and live total
- Checkout: name, phone, delivery address, confirmation
- Admin receives each order with status buttons: Confirmed / Shipped / Cancelled
- Customer is notified automatically on every status change
- "My orders" with statuses

## Run
```bash
pip install -r requirements.txt
cp .env.example .env      # paste your tokens and admin id
python barber_bot/bot.py
python shop_bot/bot.py
```

Tech: Python 3.10+, aiogram 3 (FSM, inline keyboards, routers), aiosqlite, python-dotenv.
