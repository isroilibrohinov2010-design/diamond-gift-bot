"""Telegram bot: login by Telegram account and collect diamonds (bonus points).

No game account passwords are collected. Diamonds are bonus points of the bot.
Admin credits them and fulfils diamond orders by hand.
"""

import asyncio
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("diamonds-bot")

# --------------------------------------------------------------------------
# Config (set these as environment variables on FadeHost)
# --------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or ""
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()
}
ADMIN_USERNAMES = {
    x.strip().lstrip("@").lower()
    for x in os.environ.get("ADMIN_USERNAMES", "").split(",")
    if x.strip()
}
WELCOME_BONUS = int(os.environ.get("WELCOME_BONUS", "10"))
DAILY_BONUS = int(os.environ.get("DAILY_BONUS", "10"))
REFERRAL_BONUS = int(os.environ.get("REFERRAL_BONUS", "10"))
MIN_ORDER = int(os.environ.get("MIN_ORDER", "300"))
# Telegram Stars packages: stars paid -> diamonds credited.
STAR_PACKAGES = {
    20: 100,
    50: 300,
    100: 700,
    250: 2000,
}


def _data_dir() -> Path:
    # On FadeHost /data survives deploys and restarts.
    for candidate in (os.environ.get("DATA_DIR"), "/data"):
        if candidate and Path(candidate).is_dir():
            return Path(candidate)
    return Path(__file__).resolve().parent / "data"


DATA_DIR = _data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "diamonds.db"

GAMES = {
    "free_fire": "Free Fire",
    "pubg_mobile": "PUBG Mobile",
    "mlbb": "Mobile Legends",
    "brawl_stars": "Brawl Stars",
}

BTN_BALANCE = "💎 Мой баланс"
BTN_BONUS = "🎁 Бонус дня"
BTN_INVITE = "👥 Пригласить друга"
BTN_ORDER = "🛒 Заказать алмазы"
BTN_STARS = "⭐ Купить алмазы"
BTN_CANCEL = "❌ Отмена"

BOT_USERNAME = ""


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with closing(db()) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                phone TEXT,
                diamonds INTEGER NOT NULL DEFAULT 0,
                invited_by INTEGER,
                invite_code TEXT UNIQUE NOT NULL,
                last_bonus INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                game TEXT NOT NULL,
                player_id TEXT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                processed_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS admins (
                telegram_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS star_purchases (
                charge_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                stars INTEGER NOT NULL,
                diamonds INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "game_uid" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN game_uid TEXT NOT NULL DEFAULT ''")
        conn.commit()


def get_user(tg_id: int) -> sqlite3.Row | None:
    with closing(db()) as conn:
        return conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tg_id,)).fetchone()


def new_invite_code() -> str:
    while True:
        code = secrets.token_hex(4)
        with closing(db()) as conn:
            if not conn.execute("SELECT 1 FROM users WHERE invite_code = ?", (code,)).fetchone():
                return code


def set_game_uid(tg_id: int, game_uid: str) -> None:
    with closing(db()) as conn:
        conn.execute("UPDATE users SET game_uid = ? WHERE telegram_id = ?", (game_uid, tg_id))
        conn.commit()


def record_star_purchase(tg_id: int, charge_id: str, stars: int, diamonds: int) -> bool:
    """Credit diamonds for a Telegram Stars payment. Return False if already credited."""
    with closing(db()) as conn:
        try:
            conn.execute(
                "INSERT INTO star_purchases(charge_id, user_id, stars, diamonds, created_at) VALUES(?, ?, ?, ?, ?)",
                (charge_id, tg_id, stars, diamonds, int(time.time())),
            )
        except sqlite3.IntegrityError:
            return False
        conn.execute("UPDATE users SET diamonds = diamonds + ? WHERE telegram_id = ?", (diamonds, tg_id))
        conn.commit()
        return True


def register_user(
    tg_id: int,
    username: str | None,
    full_name: str,
    phone: str,
    game_uid: str,
    ref_code: str | None,
):
    """Create the account. Return (created, inviter_id)."""
    now = int(time.time())
    with closing(db()) as conn:
        if conn.execute("SELECT 1 FROM users WHERE telegram_id = ?", (tg_id,)).fetchone():
            return False, None
        inviter = None
        if ref_code:
            row = conn.execute("SELECT telegram_id FROM users WHERE invite_code = ?", (ref_code,)).fetchone()
            if row and row["telegram_id"] != tg_id:
                inviter = row["telegram_id"]
        conn.execute(
            "INSERT INTO users(telegram_id, username, full_name, phone, game_uid, diamonds, invited_by, invite_code, last_bonus, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (tg_id, username, full_name, phone, game_uid, WELCOME_BONUS, inviter, new_invite_code(), now),
        )
        if inviter:
            conn.execute(
                "UPDATE users SET diamonds = diamonds + ? WHERE telegram_id = ?",
                (REFERRAL_BONUS, inviter),
            )
        conn.commit()
        return True, inviter


def claim_daily_bonus(tg_id: int) -> tuple[bool, int]:
    """Return (claimed, seconds_left)."""
    now = int(time.time())
    with closing(db()) as conn:
        row = conn.execute("SELECT last_bonus FROM users WHERE telegram_id = ?", (tg_id,)).fetchone()
        if not row:
            return False, 0
        elapsed = now - row["last_bonus"]
        if elapsed < 86400:
            return False, 86400 - elapsed
        conn.execute(
            "UPDATE users SET diamonds = diamonds + ?, last_bonus = ? WHERE telegram_id = ?",
            (DAILY_BONUS, now, tg_id),
        )
        conn.commit()
        return True, 0


def create_order(tg_id: int, game: str, player_id: str, amount: int) -> int | None:
    """Reserve diamonds and create a pending order. Return order id or None."""
    now = int(time.time())
    with closing(db()) as conn:
        cur = conn.execute(
            "UPDATE users SET diamonds = diamonds - ? WHERE telegram_id = ? AND diamonds >= ?",
            (amount, tg_id, amount),
        )
        if cur.rowcount == 0:
            return None
        cur = conn.execute(
            "INSERT INTO orders(user_id, game, player_id, amount, status, created_at) VALUES(?, ?, ?, ?, 'pending', ?)",
            (tg_id, game, player_id, amount, now),
        )
        conn.commit()
        return cur.lastrowid


def finish_order(order_id: int, status: str) -> sqlite3.Row | None:
    """Mark an order done or rejected. A rejected order refunds diamonds."""
    with closing(db()) as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order or order["status"] != "pending":
            return None
        conn.execute(
            "UPDATE orders SET status = ?, processed_at = ? WHERE id = ?",
            (status, int(time.time()), order_id),
        )
        if status == "rejected":
            conn.execute(
                "UPDATE users SET diamonds = diamonds + ? WHERE telegram_id = ?",
                (order["amount"], order["user_id"]),
            )
        conn.commit()
        return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def list_pending_orders() -> list[sqlite3.Row]:
    with closing(db()) as conn:
        return conn.execute(
            "SELECT o.*, u.username FROM orders o LEFT JOIN users u ON u.telegram_id = o.user_id "
            "WHERE o.status = 'pending' ORDER BY o.id"
        ).fetchall()


# --------------------------------------------------------------------------
# Keyboards and texts
# --------------------------------------------------------------------------
def login_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Войти по номеру", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_BALANCE), KeyboardButton(text=BTN_BONUS)],
            [KeyboardButton(text=BTN_INVITE), KeyboardButton(text=BTN_ORDER)],
            [KeyboardButton(text=BTN_STARS)],
        ],
        resize_keyboard=True,
    )


def cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True)


def games_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=title, callback_data=f"game:{code}")]
        for code, title in GAMES.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stars_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{stars} ⭐ → {diamonds} 💎", callback_data=f"buy_stars:{stars}")]
        for stars, diamonds in STAR_PACKAGES.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Выполнен", callback_data=f"order_done:{order_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"order_reject:{order_id}"),
        ]]
    )


def remember_admin(tg_id: int) -> None:
    """Save the chat ID of an admin matched by username, to send order notifications."""
    with closing(db()) as conn:
        conn.execute("INSERT OR IGNORE INTO admins(telegram_id) VALUES(?)", (tg_id,))
        conn.commit()


def admin_chat_ids() -> set[int]:
    with closing(db()) as conn:
        stored = {row["telegram_id"] for row in conn.execute("SELECT telegram_id FROM admins")}
    return set(ADMIN_IDS) | stored


def is_admin(user) -> bool:
    """True if the Telegram user is in ADMIN_IDS or ADMIN_USERNAMES."""
    if user.id in ADMIN_IDS:
        return True
    if user.username and user.username.lower() in ADMIN_USERNAMES:
        remember_admin(user.id)
        return True
    return False


def human_left(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m = rem // 60
    return f"{h} ч {m} мин"


def user_tag(user) -> str:
    return f"@{user.username}" if user.username else "-"


async def notify_admins(bot: Bot, text: str, reply_markup=None) -> None:
    recipients = admin_chat_ids()
    if not recipients:
        log.warning("No admins known yet: cannot send admin notification")
        return
    for admin_id in recipients:
        try:
            await bot.send_message(admin_id, text, reply_markup=reply_markup)
        except Exception as exc:
            log.warning("Cannot notify admin %s: %s", admin_id, exc)


WELCOME_TEXT = (
    "Привет! Это бот алмазов для игр.\n\n"
    "Войдите в аккаунт: поделитесь номером Telegram и укажите игровой ID (UID). "
    "После входа вы будете получать алмазы: бонус за вход, бонус дня, бонусы за друзей и покупка за звёзды.\n\n"
    "Бот не просит пароль от игрового аккаунта. Никому не сообщайте коды входа и пароли.\n\n"
    "Нажмите кнопку ниже 👇"
)


def balance_text(user: sqlite3.Row) -> str:
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{user['invite_code']}" if BOT_USERNAME else "-"
    return (
        f"💎 Ваш баланс: {user['diamonds']} алмазов\n"
        f"🆔 Ваш ID: {user['telegram_id']}\n"
        f"📞 Телефон: {user['phone']}\n"
        f"🎮 Игровой ID: {user['game_uid'] or 'не указан'}\n\n"
        f"👥 Ваша ссылка для друзей:\n{link}\n"
        f"За каждого друга: +{REFERRAL_BONUS} алмазов."
    )


# --------------------------------------------------------------------------
# FSM states
# --------------------------------------------------------------------------
class Reg(StatesGroup):
    phone = State()
    game_uid = State()


class Order(StatesGroup):
    game = State()
    player_id = State()
    amount = State()


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------
dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    user = get_user(message.from_user.id)
    if user:
        await message.answer("Вы уже вошли в аккаунт.", reply_markup=main_keyboard())
        await message.answer(balance_text(user))
        return

    ref = None
    payload = (command.args or "").strip()
    if payload.startswith("ref_"):
        ref = payload[4:]

    await state.set_state(Reg.phone)
    await state.update_data(ref=ref)
    await message.answer(WELCOME_TEXT, reply_markup=login_keyboard())


@dp.message(Command("login"))
async def cmd_login(message: Message, state: FSMContext):
    await state.clear()
    if get_user(message.from_user.id):
        await message.answer("Вы уже вошли в аккаунт.", reply_markup=main_keyboard())
        return
    await state.set_state(Reg.phone)
    await message.answer("Нажмите кнопку ниже, чтобы войти по номеру Telegram 👇", reply_markup=login_keyboard())


@dp.message(Reg.phone, F.contact)
async def reg_contact(message: Message, state: FSMContext):
    contact = message.contact
    if contact is None or contact.user_id != message.from_user.id:
        await message.answer(
            "Нужен ваш собственный номер. Нажмите кнопку «📱 Войти по номеру» ещё раз.",
            reply_markup=login_keyboard(),
        )
        return

    await state.update_data(phone=contact.phone_number)
    await state.set_state(Reg.game_uid)
    await message.answer(
        "✅ Номер получен.\n\nТеперь введите ваш игровой ID (UID) в игре. Например: 1234567890.",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(Reg.game_uid)
async def reg_game_uid(message: Message, state: FSMContext):
    game_uid = (message.text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,20}", game_uid):
        await message.answer("ID должен быть от 3 до 20 символов: буквы и цифры. Введите ещё раз:")
        return

    data = await state.get_data()
    phone = data.get("phone", "")
    created, inviter = register_user(
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
        phone=phone,
        game_uid=game_uid,
        ref_code=data.get("ref"),
    )
    await state.clear()

    if not created:
        await message.answer("Вы уже вошли в аккаунт.", reply_markup=main_keyboard())
        return

    await message.answer(
        f"✅ Вход выполнен!\n\nВам начислено {WELCOME_BONUS} алмазов за вход.",
        reply_markup=main_keyboard(),
    )
    await notify_admins(
        message.bot,
        f"👤 Новый вход в бота\n\n"
        f"Имя: {message.from_user.full_name}\n"
        f"Username: {user_tag(message.from_user)}\n"
        f"ID: {message.from_user.id}\n"
        f"Телефон: {phone}\n"
        f"Игровой ID: {game_uid}\n"
        f"Алмазов при входе: {WELCOME_BONUS}",
    )
    if inviter:
        try:
            await message.bot.send_message(
                inviter,
                f"🎉 По вашей ссылке пришёл новый игрок! Вам начислено +{REFERRAL_BONUS} алмазов.",
            )
        except Exception as exc:  # user may have blocked the bot
            log.warning("Cannot notify inviter %s: %s", inviter, exc)
        await message.answer(f"🎁 Ваш друг тоже получил {WELCOME_BONUS} алмазов.")


@dp.message(Reg.phone)
async def reg_other(message: Message):
    await message.answer(
        "Чтобы войти, нажмите кнопку «📱 Войти по номеру» под этим сообщением.",
        reply_markup=login_keyboard(),
    )


async def require_login(message: Message) -> sqlite3.Row | None:
    user = get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала войдите в аккаунт: /start", reply_markup=login_keyboard())
        return None
    return user


@dp.message(F.text == BTN_BALANCE)
async def show_balance(message: Message, state: FSMContext):
    await state.clear()
    user = await require_login(message)
    if user:
        await message.answer(balance_text(user), reply_markup=main_keyboard())


@dp.message(F.text == BTN_BONUS)
async def daily_bonus(message: Message, state: FSMContext):
    await state.clear()
    user = await require_login(message)
    if not user:
        return
    claimed, left = claim_daily_bonus(message.from_user.id)
    if claimed:
        user = get_user(message.from_user.id)
        await message.answer(
            f"🎁 Вы получили +{DAILY_BONUS} алмазов!\n\n💎 Баланс: {user['diamonds']} алмазов.",
            reply_markup=main_keyboard(),
        )
    else:
        await message.answer(
            f"⏳ Бонус дня уже получен. Следующий через {human_left(left)}.",
            reply_markup=main_keyboard(),
        )


@dp.message(F.text == BTN_INVITE)
async def invite(message: Message, state: FSMContext):
    await state.clear()
    user = await require_login(message)
    if not user:
        return
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{user['invite_code']}" if BOT_USERNAME else "-"
    await message.answer(
        f"👥 Приглашайте друзей и получайте алмазы.\n\n"
        f"Ваша ссылка:\n{link}\n\n"
        f"За каждого друга, который войдёт по ссылке: +{REFERRAL_BONUS} алмазов.\n"
        f"Друг получит +{WELCOME_BONUS} алмазов за вход.",
        reply_markup=main_keyboard(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_keyboard())


@dp.message(F.text == BTN_CANCEL)
async def btn_cancel(message: Message, state: FSMContext):
    await cmd_cancel(message, state)


@dp.message(F.text == BTN_ORDER)
async def order_start(message: Message, state: FSMContext):
    user = await require_login(message)
    if not user:
        return
    if user["diamonds"] < MIN_ORDER:
        await message.answer(
            f"Пока недостаточно алмазов. Минимальный заказ: {MIN_ORDER} алмазов.\n"
            f"Ваш баланс: {user['diamonds']}.\n\n"
            "Получайте алмазы за бонус дня и приглашайте друзей.",
            reply_markup=main_keyboard(),
        )
        return
    await state.set_state(Order.game)
    await message.answer(
        f"🛒 Заказ алмазов\n\nВаш баланс: {user['diamonds']} алмазов.\nВыберите игру:",
        reply_markup=games_keyboard(),
    )


@dp.callback_query(Order.game, F.data.startswith("game:"))
async def order_game(call: CallbackQuery, state: FSMContext):
    code = call.data.split(":", 1)[1]
    game = GAMES.get(code)
    if not game:
        await call.answer("Неизвестная игра.", show_alert=True)
        return
    await state.update_data(game=game)
    user = get_user(call.from_user.id)
    game_uid = user["game_uid"] if user else ""
    if game_uid:
        await state.update_data(player_id=game_uid)
        await state.set_state(Order.amount)
        await call.message.edit_text(
            f"Игра: {game}\n🎮 Ваш игровой ID: {game_uid}\n\n"
            f"Сколько алмазов заказать?\n"
            f"Доступно: {user['diamonds']} алмазов. Минимум: {MIN_ORDER}.\n"
            "Введите число:"
        )
    else:
        await state.set_state(Order.player_id)
        await call.message.edit_text(f"Игра: {game}\n\nВведите ваш игровой ID (UID) в игре:")
    await call.message.answer("Можно отменить кнопкой ниже.", reply_markup=cancel_keyboard())
    await call.answer()


@dp.message(Order.player_id)
async def order_player_id(message: Message, state: FSMContext):
    player_id = (message.text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,20}", player_id):
        await message.answer("ID должен быть от 3 до 20 символов: буквы и цифры. Введите ещё раз:")
        return
    set_game_uid(message.from_user.id, player_id)
    user = get_user(message.from_user.id)
    await state.update_data(player_id=player_id)
    await state.set_state(Order.amount)
    await message.answer(
        f"Игровой ID сохранён в профиле: {player_id}\n\n"
        f"Сколько алмазов заказать?\n"
        f"Доступно: {user['diamonds']} алмазов. Минимум: {MIN_ORDER}.\n"
        "Введите число:"
    )


@dp.message(Order.amount)
async def order_amount(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text.isdigit():
        await message.answer("Введите число, например: 100")
        return
    amount = int(text)
    user = get_user(message.from_user.id)
    if amount < MIN_ORDER:
        await message.answer(f"Минимальный заказ: {MIN_ORDER} алмазов. Введите другое число:")
        return
    if amount > user["diamonds"]:
        await message.answer(f"У вас только {user['diamonds']} алмазов. Введите меньшее число:")
        return

    data = await state.get_data()
    game = data.get("game", "")
    player_id = data.get("player_id", "")
    order_id = create_order(message.from_user.id, game, player_id, amount)
    if order_id is None:
        await message.answer("Недостаточно алмазов. Попробуйте снова.")
        await state.clear()
        return
    await state.clear()

    await message.answer(
        f"✅ Заказ #{order_id} создан!\n\n"
        f"🎮 Игра: {game}\n🆔 ID: {player_id}\n💎 Алмазов: {amount}\n\n"
        "Алмазы списаны с баланса. Администратор выполнит заказ и вы получите уведомление.",
        reply_markup=main_keyboard(),
    )

    recipients = admin_chat_ids()
    if not recipients:
        log.warning("No admins known yet: order #%s has nobody to notify", order_id)
        return
    uname = f"@{message.from_user.username}" if message.from_user.username else "-"
    admin_text = (
        f"🔔 Новый заказ #{order_id}\n\n"
        f"Пользователь: {message.from_user.full_name} ({uname}), ID {message.from_user.id}\n"
        f"🎮 Игра: {game}\n🆔 ID: {player_id}\n💎 Алмазов: {amount}"
    )
    for admin_id in recipients:
        try:
            await message.bot.send_message(admin_id, admin_text, reply_markup=admin_order_keyboard(order_id))
        except Exception as exc:
            log.warning("Cannot notify admin %s: %s", admin_id, exc)


@dp.message(F.text == BTN_STARS)
async def stars_menu(message: Message, state: FSMContext):
    await state.clear()
    user = await require_login(message)
    if not user:
        return
    lines = "\n".join(f"• {stars} ⭐ → {diamonds} 💎" for stars, diamonds in STAR_PACKAGES.items())
    await message.answer(
        "⭐ Покупка алмазов за звёзды Telegram.\n\n"
        f"Пакеты:\n{lines}\n\n"
        "Нажмите пакет ниже. Звёзды спишутся с баланса Telegram, алмазы придут сразу.",
        reply_markup=stars_keyboard(),
    )


@dp.callback_query(F.data.startswith("buy_stars:"))
async def buy_stars(call: CallbackQuery):
    if not get_user(call.from_user.id):
        await call.answer("Сначала войдите в аккаунт: /start", show_alert=True)
        return
    raw = call.data.split(":", 1)[1]
    stars = int(raw) if raw.isdigit() else 0
    diamonds = STAR_PACKAGES.get(stars)
    if not diamonds:
        await call.answer("Такого пакета нет.", show_alert=True)
        return
    await call.bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"{diamonds} алмазов",
        description=f"Обмен {stars} звёзд Telegram на {diamonds} алмазов в боте.",
        payload=f"stars:{stars}",
        currency="XTR",
        prices=[LabeledPrice(label=f"{stars} Stars", amount=stars)],
    )
    await call.answer()


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def stars_paid(message: Message):
    payment = message.successful_payment
    payload = payment.invoice_payload or ""
    stars = payment.total_amount
    diamonds = STAR_PACKAGES.get(stars, 0) if (payment.currency == "XTR" and payload.startswith("stars:")) else 0
    if diamonds <= 0 or not get_user(message.from_user.id):
        log.warning(
            "Unknown stars payment: currency=%s amount=%s payload=%s user=%s",
            payment.currency,
            stars,
            payload,
            message.from_user.id,
        )
        await message.answer("Оплата получена, но платёж не распознан. Напишите администратору.")
        return
    if not record_star_purchase(message.from_user.id, payment.telegram_payment_charge_id, stars, diamonds):
        await message.answer("Этот платёж уже зачтён.")
        return
    user = get_user(message.from_user.id)
    await message.answer(
        f"✅ Оплата получена: {stars} ⭐\n"
        f"💎 Начислено +{diamonds} алмазов.\n\n"
        f"Ваш баланс: {user['diamonds']} алмазов.",
        reply_markup=main_keyboard(),
    )
    await notify_admins(
        message.bot,
        f"⭐ Покупка за звёзды\n\n"
        f"Имя: {message.from_user.full_name}\n"
        f"Username: {user_tag(message.from_user)}\n"
        f"ID: {message.from_user.id}\n"
        f"Оплата: {stars} ⭐ → +{diamonds} алмазов",
    )


@dp.callback_query(F.data.startswith(("order_done:", "order_reject:")))
async def admin_process_order(call: CallbackQuery):
    if not is_admin(call.from_user):
        await call.answer("Нет доступа.", show_alert=True)
        return
    action, raw_id = call.data.split(":", 1)
    if not raw_id.isdigit():
        await call.answer("Неверный номер заказа.", show_alert=True)
        return
    status = "done" if action == "order_done" else "rejected"
    order = finish_order(int(raw_id), status)
    if not order:
        await call.answer("Заказ уже обработан.", show_alert=True)
        return

    if status == "done":
        await call.message.edit_text(call.message.text + "\n\n✅ Выполнен")
        user_text = (
            f"✅ Заказ #{order['id']} выполнен!\n\n"
            f"🎮 {order['game']} · ID {order['player_id']} · {order['amount']} алмазов."
        )
    else:
        await call.message.edit_text(call.message.text + "\n\n❌ Отклонён, алмазы возвращены")
        user_text = (
            f"❌ Заказ #{order['id']} отклонён.\n"
            f"{order['amount']} алмазов возвращены на ваш баланс."
        )
    try:
        await call.bot.send_message(order["user_id"], user_text, reply_markup=main_keyboard())
    except Exception as exc:
        log.warning("Cannot notify user %s: %s", order["user_id"], exc)
    await call.answer()


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_admin(message.from_user):
        return
    with closing(db()) as conn:
        users = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        pending = conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status = 'pending'").fetchone()["c"]
    text = (
        "🛠 Админ-панель\n\n"
        f"Пользователей: {users}\nЗаказов в ожидании: {pending}\n\n"
        "Команды:\n"
        "/orders — список заказов в ожидании\n"
        "/users — кто вошёл в бота (username, телефон, игровой ID, баланс)\n"
        "/add <ID> <алмазы> — начислить алмазы\n"
        "/addme <алмазы> — начислить алмазы себе\n"
    )
    if not ADMIN_IDS and not ADMIN_USERNAMES:
        text += "\n⚠️ Переменные ADMIN_IDS и ADMIN_USERNAMES не заданы. Добавьте свой ID или @username в переменные окружения бота."
    elif not ADMIN_IDS:
        text += "\nℹ️ Вы админ по username. Ваш ID сохранён: уведомления о заказах будут приходить сюда."
    await message.answer(text)


@dp.message(Command("add"))
async def cmd_add(message: Message, command: CommandObject):
    if not is_admin(message.from_user):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].lstrip("-").isdigit() or not parts[1].isdigit():
        await message.answer("Формат: /add <ID пользователя> <количество алмазов>")
        return
    tg_id, amount = int(parts[0]), int(parts[1])
    if amount <= 0 or not get_user(tg_id):
        await message.answer("Пользователь не найден или количество неверное.")
        return
    with closing(db()) as conn:
        conn.execute("UPDATE users SET diamonds = diamonds + ? WHERE telegram_id = ?", (amount, tg_id))
        conn.commit()
    await message.answer(f"✅ Начислено {amount} алмазов пользователю {tg_id}.")
    try:
        await message.bot.send_message(tg_id, f"🎁 Вам начислено +{amount} алмазов!\n\nПроверьте баланс: /start")
    except Exception as exc:
        log.warning("Cannot notify user %s: %s", tg_id, exc)


@dp.message(Command("addme"))
async def cmd_addme(message: Message, command: CommandObject):
    if not is_admin(message.from_user):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit() or int(raw) <= 0 or not get_user(message.from_user.id):
        await message.answer("Формат: /addme <количество алмазов>. Сначала войдите в аккаунт: /start")
        return
    amount = int(raw)
    with closing(db()) as conn:
        conn.execute(
            "UPDATE users SET diamonds = diamonds + ? WHERE telegram_id = ?",
            (amount, message.from_user.id),
        )
        conn.commit()
    await message.answer(f"✅ Вам начислено +{amount} алмазов.")


@dp.message(Command("orders"))
async def cmd_orders(message: Message):
    if not is_admin(message.from_user):
        return
    orders = list_pending_orders()
    if not orders:
        await message.answer("Заказов в ожидании нет.")
        return
    for order in orders:
        uname = f"@{order['username']}" if order["username"] else "-"
        await message.answer(
            f"Заказ #{order['id']}\n"
            f"Пользователь: {uname}, ID {order['user_id']}\n"
            f"🎮 {order['game']}\n🆔 {order['player_id']}\n💎 {order['amount']} алмазов",
            reply_markup=admin_order_keyboard(order["id"]),
        )


@dp.message(Command("users"))
async def cmd_users(message: Message):
    if not is_admin(message.from_user):
        return
    with closing(db()) as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT 30").fetchall()
    if not rows:
        await message.answer("Пользователей пока нет.")
        return
    for u in rows:
        uname = f"@{u['username']}" if u["username"] else "-"
        await message.answer(
            f"👤 {u['full_name']} ({uname})\n"
            f"ID: {u['telegram_id']}\n"
            f"📞 {u['phone']}\n"
            f"🎮 UID: {u['game_uid'] or 'не указан'}\n"
            f"💎 {u['diamonds']} алмазов"
        )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "Как получить алмазы:\n"
        f"• Войти по номеру Telegram и указать игровой ID: +{WELCOME_BONUS} алмазов\n"
        f"• Бонус дня: +{DAILY_BONUS} алмазов каждые 24 часа\n"
        f"• Пригласить друга: +{REFERRAL_BONUS} алмазов\n"
        "• Купить за звёзды Telegram: 20 ⭐ → 100 💎, 50 ⭐ → 300 💎, 100 ⭐ → 700 💎, 250 ⭐ → 2000 💎\n\n"
        f"Минимальный заказ (вывод): {MIN_ORDER} алмазов.\n"
        "Бот никогда не спрашивает пароль от игрового аккаунта."
    )


@dp.message()
async def fallback(message: Message):
    if not get_user(message.from_user.id):
        await message.answer("Нажмите /start, чтобы войти в аккаунт.")
    else:
        await message.answer("Выберите пункт меню ниже 👇", reply_markup=main_keyboard())


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
async def main() -> None:
    global BOT_USERNAME
    if not BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. Add it to the bot environment variables.")

    init_db()
    bot = Bot(BOT_TOKEN)
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    log.info(
        "Bot @%s started. Data dir: %s. Admins: ids=%s usernames=%s",
        BOT_USERNAME,
        DATA_DIR,
        sorted(ADMIN_IDS) or "none",
        sorted(ADMIN_USERNAMES) or "none",
    )
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
