import os
import json
import time
import hmac
import hashlib
import asyncio
import logging
import secrets

from urllib.parse import parse_qsl

import asyncpg
from aiohttp import web

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from telegram.error import (
    BadRequest,
    Forbidden,
    TelegramError,
)

from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)


# =====================================================
# CONFIG
# =====================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

log = logging.getLogger("star_referral")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
CHANNEL_URL = os.environ["CHANNEL_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

PUBLIC_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
FRONTEND_URL = "https://golovinovk22-blip.github.io"

WEBHOOK_SECRET = (
    os.getenv("WEBHOOK_SECRET")
    or secrets.token_urlsafe(32)
)

REWARD = 3
MIN_WITHDRAW = 15

bot_app = Application.builder().token(TOKEN).build()
db = None


# =====================================================
# DATABASE
# =====================================================

async def init_db():
    global db

    db = await asyncpg.create_pool(
        DATABASE_URL,
        ssl="require",
        min_size=1,
        max_size=5,
        command_timeout=30,
    )

    async with db.acquire() as conn:

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance INTEGER NOT NULL DEFAULT 0,
                invited_by BIGINT,
                subscribed BOOLEAN NOT NULL DEFAULT FALSE,
                rewarded BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS username TEXT
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS balance INTEGER NOT NULL DEFAULT 0
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS invited_by BIGINT
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS subscribed BOOLEAN NOT NULL DEFAULT FALSE
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS rewarded BOOLEAN NOT NULL DEFAULT FALSE
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)        # Одноразовые задания Instagram и TikTok
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_claims (
                user_id BIGINT NOT NULL,
                task_key TEXT NOT NULL,
                reward INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, task_key)
            )
        """)

        # Ежедневные бонусы
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_rewards (
                user_id BIGINT NOT NULL,
                reward_date DATE NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, reward_date)
            )
        """)

        await conn.execute("""
            ALTER TABLE withdrawals
            ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending'
        """)

        await conn.execute("""
            ALTER TABLE withdrawals
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()
        """)

        # Защита от повторных реферальных начислений
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_rewards (
                referred_user_id BIGINT PRIMARY KEY,
                inviter_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        # Журнал движения звёзд
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS balance_transactions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                transaction_type TEXT NOT NULL,
                description TEXT,
                related_id BIGINT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_users_invited_by
            ON users(invited_by)
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_withdrawals_status
            ON withdrawals(status)
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_transactions_user
            ON balance_transactions(user_id, created_at DESC)
        """)

        # Исторические подтверждённые рефералы.
        # Только фиксируем их в таблице защиты от дублей.
        # Балансы повторно НЕ увеличиваем.
        await conn.execute("""
            INSERT INTO referral_rewards (
                referred_user_id,
                inviter_id,
                amount
            )
            SELECT
                user_id,
                invited_by,
                $1
            FROM users
            WHERE rewarded = TRUE
              AND invited_by IS NOT NULL
              AND invited_by <> user_id
            ON CONFLICT (referred_user_id) DO NOTHING
        """, REWARD)

    log.info("Database initialized")


# =====================================================
# USER REGISTRATION
# =====================================================

async def register_user(user, inviter=None):

    if not user or user.is_bot:
        return

    if inviter == user.id:
        inviter = None

    async with db.acquire() as conn:

        if inviter:
            exists = await conn.fetchval("""
                SELECT 1
                FROM users
                WHERE user_id = $1
            """, inviter)

            if not exists:
                inviter = None

        await conn.execute("""
            INSERT INTO users (
                user_id,
                username,
                invited_by
            )
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO NOTHING
        """, user.id, user.username, inviter)

        await conn.execute("""
            UPDATE users
            SET username = $1
            WHERE user_id = $2
        """, user.username, user.id)


# =====================================================
# SUBSCRIPTION CHECK
# =====================================================

async def is_subscribed(user_id):

    try:
        member = await bot_app.bot.get_chat_member(
            CHANNEL_ID,
            user_id,
        )

        if member.status in ("creator", "administrator", "member"):
            return True

        if member.status == "restricted" and member.is_member:
            return True

        return False

    except (Forbidden, TelegramError):
        log.exception("Subscription check failed for %s", user_id)
        return False


# =====================================================
# REFERRAL REWARD
# =====================================================

async def confirm_referral(user_id):

    async with db.acquire() as conn:

        async with conn.transaction():

            user = await conn.fetchrow("""
                SELECT invited_by, rewarded
                FROM users
                WHERE user_id = $1
                FOR UPDATE
            """, user_id)

            if not user:
                return False

            if user["rewarded"]:
                return False

            inviter = user["invited_by"]

            if not inviter or inviter == user_id:

                await conn.execute("""
                    UPDATE users
                    SET subscribed = TRUE
                    WHERE user_id = $1
                """, user_id)

                return False

            inviter_exists = await conn.fetchval("""
                SELECT 1
                FROM users
                WHERE user_id = $1
            """, inviter)

            if not inviter_exists:

                await conn.execute("""
                    UPDATE users
                    SET subscribed = TRUE
                    WHERE user_id = $1
                """, user_id)

                return False

            inserted = await conn.fetchval("""
                INSERT INTO referral_rewards (
                    referred_user_id,
                    inviter_id,
                    amount
                )
                VALUES ($1, $2, $3)
                ON CONFLICT (referred_user_id) DO NOTHING
                RETURNING referred_user_id
            """, user_id, inviter, REWARD)

            if inserted:

                await conn.execute("""
                    UPDATE users
                    SET balance = balance + $1
                    WHERE user_id = $2
                """, REWARD, inviter)

                await conn.execute("""
                    INSERT INTO balance_transactions (
                        user_id,
                        amount,
                        transaction_type,
                        description,
                        related_id
                    )
                    VALUES ($1, $2, 'referral', $3, $4)
                """, inviter, REWARD, "Награда за реферала", user_id)

            await conn.execute("""
                UPDATE users
                SET rewarded = TRUE,
                    subscribed = TRUE
                WHERE user_id = $1
            """, user_id)

            return bool(inserted)


# =====================================================
# MENU
# =====================================================

async def send_or_edit(update, text, markup=None):

    if update.callback_query:

        try:
            await update.callback_query.edit_message_text(
                text,
                reply_markup=markup,
            )
        except BadRequest:
            await update.callback_query.message.reply_text(
                text,
                reply_markup=markup,
            )

    else:
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
        )


import os
import json
import time
import hmac
import hashlib
import asyncio
import logging
import secrets

from urllib.parse import parse_qsl

import asyncpg
from aiohttp import web

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from telegram.error import (
    BadRequest,
    Forbidden,
    TelegramError,
)

from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)


# =====================================================
# CONFIG
# =====================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

log = logging.getLogger("star_referral")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
CHANNEL_URL = os.environ["CHANNEL_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

PUBLIC_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
FRONTEND_URL = "https://golovinovk22-blip.github.io"

WEBHOOK_SECRET = (
    os.getenv("WEBHOOK_SECRET")
    or secrets.token_urlsafe(32)
)

REWARD = 3
MIN_WITHDRAW = 15

bot_app = Application.builder().token(TOKEN).build()
db = None


# =====================================================
# DATABASE
# =====================================================

async def init_db():
    global db

    db = await asyncpg.create_pool(
        DATABASE_URL,
        ssl="require",
        min_size=1,
        max_size=5,
        command_timeout=30,
    )

    async with db.acquire() as conn:

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance INTEGER NOT NULL DEFAULT 0,
                invited_by BIGINT,
                subscribed BOOLEAN NOT NULL DEFAULT FALSE,
                rewarded BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS username TEXT
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS balance INTEGER NOT NULL DEFAULT 0
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS invited_by BIGINT
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS subscribed BOOLEAN NOT NULL DEFAULT FALSE
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS rewarded BOOLEAN NOT NULL DEFAULT FALSE
        """)

        await conn.execute("""
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)        # Одноразовые задания Instagram и TikTok
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_claims (
                user_id BIGINT NOT NULL,
                task_key TEXT NOT NULL,
                reward INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, task_key)
            )
        """)

        # Ежедневные бонусы
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_rewards (
                user_id BIGINT NOT NULL,
                reward_date DATE NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, reward_date)
            )
        """)

        await conn.execute("""
            ALTER TABLE withdrawals
            ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending'
        """)

        await conn.execute("""
            ALTER TABLE withdrawals
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()
        """)

        # Защита от повторных реферальных начислений
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_rewards (
                referred_user_id BIGINT PRIMARY KEY,
                inviter_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        # Журнал движения звёзд
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS balance_transactions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                transaction_type TEXT NOT NULL,
                description TEXT,
                related_id BIGINT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_users_invited_by
            ON users(invited_by)
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_withdrawals_status
            ON withdrawals(status)
        """)

        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_transactions_user
            ON balance_transactions(user_id, created_at DESC)
        """)

        # Исторические подтверждённые рефералы.
        # Только фиксируем их в таблице защиты от дублей.
        # Балансы повторно НЕ увеличиваем.
        await conn.execute("""
            INSERT INTO referral_rewards (
                referred_user_id,
                inviter_id,
                amount
            )
            SELECT
                user_id,
                invited_by,
                $1
            FROM users
            WHERE rewarded = TRUE
              AND invited_by IS NOT NULL
              AND invited_by <> user_id
            ON CONFLICT (referred_user_id) DO NOTHING
        """, REWARD)

    log.info("Database initialized")


# =====================================================
# USER REGISTRATION
# =====================================================

async def register_user(user, inviter=None):

    if not user or user.is_bot:
        return

    if inviter == user.id:
        inviter = None

    async with db.acquire() as conn:

        if inviter:
            exists = await conn.fetchval("""
                SELECT 1
                FROM users
                WHERE user_id = $1
            """, inviter)

            if not exists:
                inviter = None

        await conn.execute("""
            INSERT INTO users (
                user_id,
                username,
                invited_by
            )
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO NOTHING
        """, user.id, user.username, inviter)

        await conn.execute("""
            UPDATE users
            SET username = $1
            WHERE user_id = $2
        """, user.username, user.id)


# =====================================================
# SUBSCRIPTION CHECK
# =====================================================

async def is_subscribed(user_id):

    try:
        member = await bot_app.bot.get_chat_member(
            CHANNEL_ID,
            user_id,
        )

        if member.status in ("creator", "administrator", "member"):
            return True

        if member.status == "restricted" and member.is_member:
            return True

        return False

    except (Forbidden, TelegramError):
        log.exception("Subscription check failed for %s", user_id)
        return False


# =====================================================
# REFERRAL REWARD
# =====================================================

async def confirm_referral(user_id):

    async with db.acquire() as conn:

        async with conn.transaction():

            user = await conn.fetchrow("""
                SELECT invited_by, rewarded
                FROM users
                WHERE user_id = $1
                FOR UPDATE
            """, user_id)

            if not user:
                return False

            if user["rewarded"]:
                return False

            inviter = user["invited_by"]

            if not inviter or inviter == user_id:

                await conn.execute("""
                    UPDATE users
                    SET subscribed = TRUE
                    WHERE user_id = $1
                """, user_id)

                return False

            inviter_exists = await conn.fetchval("""
                SELECT 1
                FROM users
                WHERE user_id = $1
            """, inviter)

            if not inviter_exists:

                await conn.execute("""
                    UPDATE users
                    SET subscribed = TRUE
                    WHERE user_id = $1
                """, user_id)

                return False

            inserted = await conn.fetchval("""
                INSERT INTO referral_rewards (
                    referred_user_id,
                    inviter_id,
                    amount
                )
                VALUES ($1, $2, $3)
                ON CONFLICT (referred_user_id) DO NOTHING
                RETURNING referred_user_id
            """, user_id, inviter, REWARD)

            if inserted:

                await conn.execute("""
                    UPDATE users
                    SET balance = balance + $1
                    WHERE user_id = $2
                """, REWARD, inviter)

                await conn.execute("""
                    INSERT INTO balance_transactions (
                        user_id,
                        amount,
                        transaction_type,
                        description,
                        related_id
                    )
                    VALUES ($1, $2, 'referral', $3, $4)
                """, inviter, REWARD, "Награда за реферала", user_id)

            await conn.execute("""
                UPDATE users
                SET rewarded = TRUE,
                    subscribed = TRUE
                WHERE user_id = $1
            """, user_id)

            return bool(inserted)


# =====================================================
# MENU
# =====================================================

async def send_or_edit(update, text, markup=None):

    if update.callback_query:

        try:
            await update.callback_query.edit_message_text(
                text,
                reply_markup=markup,
            )
        except BadRequest:
            await update.callback_query.message.reply_text(
                text,
                reply_markup=markup,
            )

    else:
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
        )


async def show_menu(update, context):

    user = update.effective_user

    if not user:
        return

    subscribed = await is_subscribed(user.id)

    if not subscribed:

        keyboard = InlineKeyboardMarkup([
    [
        InlineKeyboardButton(
            "👥 Пригласить друзей",
            callback_data="invite",
        )
    ],
    [
        InlineKeyboardButton(
            "🎯 Задания",
            callback_data="tasks",
        )
    ],
    [
        InlineKeyboardButton(
            "💸 Вывести звёзды",
            callback_data="withdraw",
        )
    ],
    [
        InlineKeyboardButton(
            "🔄 Обновить",
            callback_data="refresh",
        )
    ],
])
# =====================================================
# START
# =====================================================

async def home(update, context):

    user = update.effective_user

    if not user:
        return

    inviter = None

    if context.args:

        value = context.args[0]

        if value.startswith("ref_"):

            try:
                inviter = int(value[4:])
            except ValueError:
                inviter = None

    await register_user(user, inviter)
    await show_menu(update, context)


# =====================================================
# WITHDRAWAL CREATION
# =====================================================

async def create_withdrawal(user_id, amount):

    try:
        amount = int(amount)
    except (ValueError, TypeError):
        return None

    if amount < MIN_WITHDRAW:
        return None

    async with db.acquire() as conn:

        async with conn.transaction():

            row = await conn.fetchrow("""
                UPDATE users
                SET balance = balance - $1
                WHERE user_id = $2
                  AND balance >= $1
                RETURNING balance
            """, amount, user_id)

            if not row:
                return None

            request_id = await conn.fetchval("""
                INSERT INTO withdrawals (
                    user_id,
                    amount,
                    status
                )
                VALUES ($1, $2, 'pending')
                RETURNING id
            """, user_id, amount)

            await conn.execute("""
                INSERT INTO balance_transactions (
                    user_id,
                    amount,
                    transaction_type,
                    description,
                    related_id
                )
                VALUES ($1, $2, 'withdrawal', $3, $4)
            """, user_id, -amount, "Заявка на вывод", request_id)

            return request_id


# =====================================================
# ADMIN NOTIFICATION
# =====================================================

async def notify_admin(request_id, user_id, amount):

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Выплачено",
                callback_data=f"paid_{request_id}",
            ),
            InlineKeyboardButton(
                "❌ Отклонить",
                callback_data=f"reject_{request_id}",
            ),
        ]
    ])

    try:

        await bot_app.bot.send_message(
            ADMIN_ID,
            (
                f"📥 Новая заявка №{request_id}\n\n"
                f"👤 Пользователь: {user_id}\n"
                f"💰 Сумма: {amount} ⭐"
            ),
            reply_markup=keyboard,
        )

    except TelegramError:
        log.exception("Admin notification failed")


# =====================================================
# WITHDRAWAL AMOUNT INPUT
# =====================================================

async def request_withdrawal_amount(update, context):

    context.user_data["awaiting_withdrawal_amount"] = True

    await update.effective_message.reply_text(
        f"💸 Введи сумму для вывода.\n\n"
        f"Минимум: {MIN_WITHDRAW} ⭐\n"
        "Можно вывести любую сумму в пределах твоего баланса."
    )


async def receive_withdrawal_amount(update, context):

    if not context.user_data.get("awaiting_withdrawal_amount"):
        return

    context.user_data["awaiting_withdrawal_amount"] = False

    user_id = update.effective_user.id
    value = update.effective_message.text.strip()

    try:
        amount = int(value)
    except ValueError:

        await update.effective_message.reply_text(
            "❌ Введи сумму целым числом."
        )
        return

    if amount < MIN_WITHDRAW:

        await update.effective_message.reply_text(
            f"❌ Минимальный вывод — {MIN_WITHDRAW} ⭐."
        )
        return

    request_id = await create_withdrawal(user_id, amount)

    if not request_id:

        await update.effective_message.reply_text(
            "❌ Недостаточно звёзд на балансе."
        )
        return

    await update.effective_message.reply_text(
        f"✅ Заявка №{request_id} принята.\n"
        f"Сумма: {amount} ⭐\n\n"
        "Ожидай проверки администратором."
    )

    await notify_admin(request_id, user_id, amount)


# =====================================================
# ADMIN: WITHDRAWAL LIST
# =====================================================

async def show_pending_withdrawals(message):

    async with db.acquire() as conn:

        requests = await conn.fetch("""
            SELECT id, user_id, amount, created_at
            FROM withdrawals
            WHERE status = 'pending'
            ORDER BY created_at ASC
            LIMIT 30
        """)

    if not requests:

        await message.reply_text("📭 Ожидающих заявок нет.")
        return

    await message.reply_text(
        f"💸 ОЖИДАЮЩИЕ ЗАЯВКИ: {len(requests)}"
    )

    for request in requests:

        request_id = request["id"]

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "✅ Выплачено",
                    callback_data=f"paid_{request_id}",
                ),
                InlineKeyboardButton(
                    "❌ Отклонить",
                    callback_data=f"reject_{request_id}",
                ),
            ]
        ])

        await message.reply_text(
            f"📥 Заявка №{request_id}\n"
            f"👤 ID: {request['user_id']}\n"
            f"💰 Сумма: {request['amount']} ⭐\n"
            f"📅 Создана: {request['created_at']}",
            reply_markup=keyboard,
        )


# =====================================================
# ADMIN: WITHDRAWAL HISTORY
# =====================================================

async def show_withdrawal_history(message, target_id=None):

    async with db.acquire() as conn:

        if target_id:

            rows = await conn.fetch("""
                SELECT id, user_id, amount, status, created_at
                FROM withdrawals
                WHERE user_id = $1
                ORDER BY created_at DESC
                LIMIT 20
            """, target_id)

        else:

            rows = await conn.fetch("""
                SELECT id, user_id, amount, status, created_at
                FROM withdrawals
                ORDER BY created_at DESC
                LIMIT 20
            """)

    if not rows:

        await message.reply_text("История заявок пуста.")
        return

    lines = ["📚 ИСТОРИЯ ЗАЯВОК\n"]

    for row in rows:

        status_names = {
            "pending": "⏳ Ожидает",
            "paid": "✅ Выплачено",
            "rejected": "❌ Отклонено",
        }

        status = status_names.get(
            row["status"],
            row["status"],
        )

        lines.append(
            f"№{row['id']} | {row['user_id']}\n"
            f"{row['amount']} ⭐ | {status}\n"
            f"{row['created_at']}\n"
        )

    await message.reply_text("\n".join(lines))


# =====================================================
# ADMIN: USER SEARCH
# =====================================================

async def user_info(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 1:

        await update.message.reply_text(
            "Использование:\n/user TELEGRAM_ID"
        )
        return

    try:
        target_id = int(context.args[0])
    except ValueError:

        await update.message.reply_text("Некорректный Telegram ID.")
        return

    async with db.acquire() as conn:

        user = await conn.fetchrow("""
            SELECT *
            FROM users
            WHERE user_id = $1
        """, target_id)

        if not user:

            await update.message.reply_text("Пользователь не найден.")
            return

        referrals = await conn.fetchval("""
            SELECT COUNT(*)
            FROM referral_rewards
            WHERE inviter_id = $1
        """, target_id)

        withdrawals = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE user_id = $1
        """, target_id)

    await update.message.reply_text(
        "👤 ИНФОРМАЦИЯ О ПОЛЬЗОВАТЕЛЕ\n\n"
        f"ID: {user['user_id']}\n"
        f"Username: @{user['username'] or 'не указан'}\n"
        f"Баланс: {user['balance']} ⭐\n"
        f"Пригласил: {user['invited_by'] or 'нет'}\n"
        f"Подтверждённых друзей: {referrals}\n"
        f"Награда получена: {'да' if user['rewarded'] else 'нет'}\n"
        f"Заявок на вывод: {withdrawals}\n"
        f"Регистрация: {user['created_at']}"
    )


# =====================================================
# ADMIN PANEL
# =====================================================

async def admin(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    async with db.acquire() as conn:

        users = await conn.fetchval("""
            SELECT COUNT(*) FROM users
        """)

        pending = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE status = 'pending'
        """)

        balance = await conn.fetchval("""
            SELECT COALESCE(SUM(balance), 0)
            FROM users
        """)

        referrals = await conn.fetchval("""
            SELECT COUNT(*)
            FROM referral_rewards
        """)

        paid = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE status = 'paid'
        """)

        rejected = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE status = 'rejected'
        """)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "💸 Заявки на вывод",
                callback_data="admin_withdrawals",
            )
        ],
        [
            InlineKeyboardButton(
                "📚 История заявок",
                callback_data="admin_history",
            )
        ],
    ])

    await update.message.reply_text(
        "⭐ STAR REFERRAL — ADMIN\n\n"
        f"👤 Пользователей: {users}\n"
        f"👥 Подтверждённых рефералов: {referrals}\n"
        f"📥 Ожидают вывода: {pending}\n"
        f"✅ Выплаченных заявок: {paid}\n"
        f"❌ Отклонённых заявок: {rejected}\n"
        f"💰 Общий баланс: {balance} ⭐\n\n"
        "Команды:\n"
        "/user ID — найти пользователя\n"
        "/addstars ID СУММА — начислить звёзды\n"
        "/history — история заявок\n"
        "/history ID — заявки пользователя",
        reply_markup=keyboard,
    )


# =====================================================
# ADMIN: ADD STARS
# =====================================================

async def addstars(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 2:

        await update.message.reply_text(
            "Использование:\n"
            "/addstars USER_ID AMOUNT\n\n"
            "Пример:\n"
            "/addstars 123456789 10"
        )
        return

    try:

        target_id = int(context.args[0])
        amount = int(context.args[1])

        if amount <= 0:
            raise ValueError

    except ValueError:

        await update.message.reply_text(
            "Укажи корректный ID и положительную сумму."
        )
        return

    async with db.acquire() as conn:

        async with conn.transaction():

            result = await conn.fetchrow("""
                UPDATE users
                SET balance = balance + $1
                WHERE user_id = $2
                RETURNING balance
            """, amount, target_id)

            if not result:

                await update.message.reply_text(
                    "Пользователь не найден."
                )
                return

            await conn.execute("""
                INSERT INTO balance_transactions (
                    user_id,
                    amount,
                    transaction_type,
                    description
                )
                VALUES ($1, $2, 'admin_credit', $3)
            """, target_id, amount, "Начисление администратором")

    await update.message.reply_text(
        f"✅ Начислено {amount} ⭐ пользователю {target_id}.\n"
        f"Новый баланс: {result['balance']} ⭐"
    )

    try:

        await bot_app.bot.send_message(
            target_id,
            f"🎁 Администратор начислил тебе {amount} ⭐."
        )

    except TelegramError:
        log.warning("Could not notify user %s", target_id)


# =====================================================
# ADMIN: HISTORY COMMAND
# =====================================================

async def history_command(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    target_id = None

    if context.args:

        try:
            target_id = int(context.args[0])
        except ValueError:

            await update.message.reply_text(
                "Укажи корректный Telegram ID."
            )
            return

    await show_withdrawal_history(
        update.message,
        target_id,
    )

# =====================================================
# TASKS
# =====================================================

INSTAGRAM_URL = "https://www.instagram.com/kirill__sv123/"
TIKTOK_URL = "https://www.tiktok.com/@kirill_sviridov_123"

async def show_tasks(query):

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📸 Подписаться на Instagram",
                url=INSTAGRAM_URL,
            )
        ],
        [
            InlineKeyboardButton(
                "✅ Проверить Instagram",
                callback_data="task_instagram",
            )
        ],
        [
            InlineKeyboardButton(
                "🎵 Подписаться на TikTok",
                url=TIKTOK_URL,
            )
        ],
        [
            InlineKeyboardButton(
                "✅ Проверить TikTok",
                callback_data="task_tiktok",
            )
        ],
        [
            InlineKeyboardButton(
                "🎁 Забрать ежедневный бонус",
                callback_data="task_daily",
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Главное меню",
                callback_data="refresh",
            )
        ],
    ])

    await query.message.reply_text(
        "🎯 ЗАДАНИЯ STAR REFERRAL\n\n"
        "📸 Instagram — 5 ⭐\n"
        "🎵 TikTok — 5 ⭐\n"
        "🎁 Ежедневный вход — 2 ⭐\n\n"
        "Выполняй задания и получай награды!",
        reply_markup=keyboard,
    )
# =====================================================
# BOT BUTTONS
# =====================================================

async def buttons(update, context):

    query = update.callback_query
    user_id = query.from_user.id
    action = query.data

    try:
        await query.answer()
    except BadRequest:
        pass

    if action in ("check", "refresh"):

        await show_menu(update, context)
        return

    if action == "invite":

        username = (await bot_app.bot.get_me()).username

        link = f"https://t.me/{username}?start=ref_{user_id}"

        await query.message.reply_text(
            "👥 Твоя реферальная ссылка:\n\n"
            f"{link}\n\n"
            f"За каждого подтверждённого друга — {REWARD} ⭐."
        )
        return

    if action == "withdraw":

        async with db.acquire() as conn:

            balance = await conn.fetchval("""
                SELECT balance
                FROM users
                WHERE user_id = $1
            """, user_id)

        if not balance or balance < MIN_WITHDRAW:

            await query.message.reply_text(
                f"Недостаточно звёзд.\n"
                f"Минимальный вывод — {MIN_WITHDRAW} ⭐."
            )
            return

        await request_withdrawal_amount(
            query.message,
            context,
        )
        return

    if action == "admin_withdrawals":

        if user_id != ADMIN_ID:
            return

        await show_pending_withdrawals(query.message)
        return

    if action == "admin_history":

        if user_id != ADMIN_ID:
            return

        await show_withdrawal_history(query.message)
        return

    if action.startswith(("paid_", "reject_")):

        if user_id != ADMIN_ID:
            return

        try:
            request_id = int(action.split("_", 1)[1])
        except ValueError:
            return

        status = (
            "paid"
            if action.startswith("paid_")
            else "rejected"
        )

        async with db.acquire() as conn:

            async with conn.transaction():

                request = await conn.fetchrow("""
                    SELECT *
                    FROM withdrawals
                    WHERE id = $1
                      AND status = 'pending'
                    FOR UPDATE
                """, request_id)

                if not request:

                    await query.message.reply_text(
                        "⚠️ Эта заявка уже обработана."
                    )
                    return

                await conn.execute("""
                    UPDATE withdrawals
                    SET status = $1
                    WHERE id = $2
                """, status, request_id)

                if status == "rejected":

                    await conn.execute("""
                        UPDATE users
                        SET balance = balance + $1
                        WHERE user_id = $2
                    """, request["amount"], request["user_id"])

                    await conn.execute("""
                        INSERT INTO balance_transactions (
                            user_id,
                            amount,
                            transaction_type,
                            description,
                            related_id
                        )
                        VALUES ($1, $2, 'withdrawal_refund', $3, $4)
                    """,
                        request["user_id"],
                        request["amount"],
                        "Возврат отклонённой заявки",
                        request_id,
                    )

        try:

            if status == "paid":

                await bot_app.bot.send_message(
                    request["user_id"],
                    f"✅ Заявка №{request_id} отмечена как выплаченная."
                )

            else:

                await bot_app.bot.send_message(
                    request["user_id"],
                    f"❌ Заявка №{request_id} отклонена.\n"
                    "Звёзды возвращены на баланс."
                )

        except TelegramError:
            log.exception("User notification failed")

        await query.message.reply_text(
            f"Заявка №{request_id}: "
            f"{'выплачена' if status == 'paid' else 'отклонена'}."
        )
        return


# =====================================================
# MINI APP AUTH
# =====================================================

def verify_telegram_data(init_data):

    if not init_data:
        return None

    try:

        values = dict(
            parse_qsl(
                init_data,
                keep_blank_values=True,
            )
        )

        received_hash = values.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(values.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            TOKEN.encode(),
            hashlib.sha256,
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash,
        ):
            return None

        auth_date = int(values.get("auth_date", "0"))
        now = int(time.time())

        if auth_date > now + 60:
            return None

        if now - auth_date > 86400:
            return None

        user = json.loads(values["user"])

        if user.get("is_bot") or not user.get("id"):
            return None

        return user

    except (ValueError, KeyError, TypeError):
        return None


#
# =====================================================
# CORS
# =====================================================

def cors_headers():
    return {
        "Access-Control-Allow-Origin": FRONTEND_URL,
        "Access-Control-Allow-Headers": (
            "Content-Type, X-Telegram-Init-Data"
        ),
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def api_json(data, status=200):
    return web.json_response(
        data,
        status=status,
        headers=cors_headers(),
    )


# =====================================================
# MINI APP ACCOUNT API
# =====================================================

async def api_me(request):

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=cors_headers(),
        )

    try:
        init_data = request.headers.get(
            "X-Telegram-Init-Data",
            "",
        )

        user = verify_telegram_data(init_data)

        if not user:
            return api_json(
                {"success": False, "error": "Unauthorized"},
                status=401,
            )

        user_id = int(user["id"])

        telegram_user = type(
            "TelegramUser",
            (),
            {
                "id": user_id,
                "username": user.get("username"),
                "is_bot": False,
            },
        )()

        await register_user(telegram_user)

        async with db.acquire() as conn:

            row = await conn.fetchrow("""
                SELECT
                    balance,
                    (
                        SELECT COUNT(*)
                        FROM referral_rewards
                        WHERE inviter_id = $1
                    ) AS friends
                FROM users
                WHERE user_id = $1
            """, user_id)

            if not row:
                return api_json(
                    {
                        "success": False,
                        "error": "User not found",
                    },
                    status=404,
                )

            earned = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0)
                FROM referral_rewards
                WHERE inviter_id = $1
            """, user_id)

        return api_json({
            "success": True,
            "balance": int(row["balance"] or 0),
            "friends": int(row["friends"] or 0),
            "earned": int(earned or 0),
            "username": (
                user.get("username")
                or user.get("first_name")
                or "Пользователь"
            ),
            "min_withdraw": MIN_WITHDRAW,
        })

    except Exception:
        log.exception("MINI APP API_ME ERROR")

        return api_json(
            {
                "success": False,
                "error": "Ошибка загрузки аккаунта",
            },
            status=500,
        )


# =====================================================
# MINI APP WITHDRAW API
# =====================================================

async def api_withdraw(request):

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=cors_headers(),
        )

    try:
        init_data = request.headers.get(
            "X-Telegram-Init-Data",
            "",
        )

        user = verify_telegram_data(init_data)

        if not user:
            return api_json(
                {
                    "success": False,
                    "error": "Unauthorized",
                },
                status=401,
            )

        user_id = int(user["id"])

        amount = MIN_WITHDRAW

        if request.can_read_body:
            body = await request.json()

            if not isinstance(body, dict):
                return api_json(
                    {
                        "success": False,
                        "error": "Некорректный запрос",
                    },
                    status=400,
                )

            if "amount" in body:
                raw_amount = body["amount"]

                if isinstance(raw_amount, bool):
                    raise ValueError("Invalid amount")

                amount = int(raw_amount)

        if amount < MIN_WITHDRAW:
            return api_json(
                {
                    "success": False,
                    "error": (
                        f"Минимальный вывод — {MIN_WITHDRAW} ⭐"
                    ),
                },
                status=400,
            )

        request_id = await create_withdrawal(
            user_id,
            amount,
        )

        if not request_id:
            return api_json(
                {
                    "success": False,
                    "error": "Недостаточно звёзд на балансе",
                },
                status=400,
            )

        await notify_admin(
            request_id,
            user_id,
            amount,
        )

        return api_json({
            "success": True,
            "request_id": request_id,
            "amount": amount,
            "message": "Заявка принята",
        })

    except (ValueError, TypeError):
        return api_json(
            {
                "success": False,
                "error": "Укажи корректную сумму",
            },
            status=400,
        )

    except Exception:
        log.exception("MINI APP API_WITHDRAW ERROR")

        return api_json(
            {
                "success": False,
                "error": "Ошибка создания заявки",
            },
            status=500,
        )

# =====================================================
# TELEGRAM WEBHOOK
# =====================================================

async def webhook(request):

    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    )

    if not secret or not hmac.compare_digest(
        secret,
        WEBHOOK_SECRET,
    ):
        raise web.HTTPForbidden()

    try:

        data = await request.json()

        update = Update.de_json(
            data,
            bot_app.bot,
        )

        await bot_app.update_queue.put(update)

    except Exception:

        log.exception("Webhook update error")
        raise web.HTTPBadRequest()

    return web.Response(text="OK")


# =====================================================
# HEALTH CHECK
# =====================================================

async def health(request):

    return web.Response(
        text="STAR REFERRAL OK"
    )


# =====================================================
# START SERVER
# =====================================================

async def main():

    await init_db()

    bot_app.add_handler(
        CommandHandler("start", home)
    )

    bot_app.add_handler(
        CommandHandler("admin", admin)
    )

    bot_app.add_handler(
        CommandHandler("addstars", addstars)
    )

    bot_app.add_handler(
        CommandHandler("user", user_info)
    )

    bot_app.add_handler(
        CommandHandler("history", history_command)
    )

    bot_app.add_handler(
        CallbackQueryHandler(buttons)
    )

    bot_app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_withdrawal_amount,
        )
    )

    await bot_app.initialize()
    await bot_app.start()

    app = web.Application()

    app.router.add_get("/", health)

    app.router.add_route(
        "*",
        "/api/me",
        api_me,
    )

    app.router.add_route(
        "*",
        "/api/withdraw",
        api_withdraw,
    )

    app.router.add_post(
        "/telegram-webhook",
        webhook,
    )

    runner = web.AppRunner(app)

    await runner.setup()

    port = int(
        os.environ.get("PORT", "10000")
    )

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port,
    )

    await site.start()

    await bot_app.bot.set_webhook(
        url=f"{PUBLIC_URL}/telegram-webhook",
        secret_token=WEBHOOK_SECRET,
    )

    log.info("STAR REFERRAL 2.0 started")

    try:

        await asyncio.Event().wait()

    finally:

        # Не удаляем webhook при перезапуске Render.
        await runner.cleanup()

        await bot_app.stop()
        await bot_app.shutdown()

        await db.close()


if __name__ == "__main__":
    asyncio.run(main())

# =====================================================
# START
# =====================================================

async def home(update, context):

    user = update.effective_user

    if not user:
        return

    inviter = None

    if context.args:

        value = context.args[0]

        if value.startswith("ref_"):

            try:
                inviter = int(value[4:])
            except ValueError:
                inviter = None

    await register_user(user, inviter)
    await show_menu(update, context)


# =====================================================
# WITHDRAWAL CREATION
# =====================================================

async def create_withdrawal(user_id, amount):

    try:
        amount = int(amount)
    except (ValueError, TypeError):
        return None

    if amount < MIN_WITHDRAW:
        return None

    async with db.acquire() as conn:

        async with conn.transaction():

            row = await conn.fetchrow("""
                UPDATE users
                SET balance = balance - $1
                WHERE user_id = $2
                  AND balance >= $1
                RETURNING balance
            """, amount, user_id)

            if not row:
                return None

            request_id = await conn.fetchval("""
                INSERT INTO withdrawals (
                    user_id,
                    amount,
                    status
                )
                VALUES ($1, $2, 'pending')
                RETURNING id
            """, user_id, amount)

            await conn.execute("""
                INSERT INTO balance_transactions (
                    user_id,
                    amount,
                    transaction_type,
                    description,
                    related_id
                )
                VALUES ($1, $2, 'withdrawal', $3, $4)
            """, user_id, -amount, "Заявка на вывод", request_id)

            return request_id


# =====================================================
# ADMIN NOTIFICATION
# =====================================================

async def notify_admin(request_id, user_id, amount):

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Выплачено",
                callback_data=f"paid_{request_id}",
            ),
            InlineKeyboardButton(
                "❌ Отклонить",
                callback_data=f"reject_{request_id}",
            ),
        ]
    ])

    try:

        await bot_app.bot.send_message(
            ADMIN_ID,
            (
                f"📥 Новая заявка №{request_id}\n\n"
                f"👤 Пользователь: {user_id}\n"
                f"💰 Сумма: {amount} ⭐"
            ),
            reply_markup=keyboard,
        )

    except TelegramError:
        log.exception("Admin notification failed")


# =====================================================
# WITHDRAWAL AMOUNT INPUT
# =====================================================

async def request_withdrawal_amount(update, context):

    context.user_data["awaiting_withdrawal_amount"] = True

    await update.effective_message.reply_text(
        f"💸 Введи сумму для вывода.\n\n"
        f"Минимум: {MIN_WITHDRAW} ⭐\n"
        "Можно вывести любую сумму в пределах твоего баланса."
    )


async def receive_withdrawal_amount(update, context):

    if not context.user_data.get("awaiting_withdrawal_amount"):
        return

    context.user_data["awaiting_withdrawal_amount"] = False

    user_id = update.effective_user.id
    value = update.effective_message.text.strip()

    try:
        amount = int(value)
    except ValueError:

        await update.effective_message.reply_text(
            "❌ Введи сумму целым числом."
        )
        return

    if amount < MIN_WITHDRAW:

        await update.effective_message.reply_text(
            f"❌ Минимальный вывод — {MIN_WITHDRAW} ⭐."
        )
        return

    request_id = await create_withdrawal(user_id, amount)

    if not request_id:

        await update.effective_message.reply_text(
            "❌ Недостаточно звёзд на балансе."
        )
        return

    await update.effective_message.reply_text(
        f"✅ Заявка №{request_id} принята.\n"
        f"Сумма: {amount} ⭐\n\n"
        "Ожидай проверки администратором."
    )

    await notify_admin(request_id, user_id, amount)


# =====================================================
# ADMIN: WITHDRAWAL LIST
# =====================================================

async def show_pending_withdrawals(message):

    async with db.acquire() as conn:

        requests = await conn.fetch("""
            SELECT id, user_id, amount, created_at
            FROM withdrawals
            WHERE status = 'pending'
            ORDER BY created_at ASC
            LIMIT 30
        """)

    if not requests:

        await message.reply_text("📭 Ожидающих заявок нет.")
        return

    await message.reply_text(
        f"💸 ОЖИДАЮЩИЕ ЗАЯВКИ: {len(requests)}"
    )

    for request in requests:

        request_id = request["id"]

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "✅ Выплачено",
                    callback_data=f"paid_{request_id}",
                ),
                InlineKeyboardButton(
                    "❌ Отклонить",
                    callback_data=f"reject_{request_id}",
                ),
            ]
        ])

        await message.reply_text(
            f"📥 Заявка №{request_id}\n"
            f"👤 ID: {request['user_id']}\n"
            f"💰 Сумма: {request['amount']} ⭐\n"
            f"📅 Создана: {request['created_at']}",
            reply_markup=keyboard,
        )


# =====================================================
# ADMIN: WITHDRAWAL HISTORY
# =====================================================

async def show_withdrawal_history(message, target_id=None):

    async with db.acquire() as conn:

        if target_id:

            rows = await conn.fetch("""
                SELECT id, user_id, amount, status, created_at
                FROM withdrawals
                WHERE user_id = $1
                ORDER BY created_at DESC
                LIMIT 20
            """, target_id)

        else:

            rows = await conn.fetch("""
                SELECT id, user_id, amount, status, created_at
                FROM withdrawals
                ORDER BY created_at DESC
                LIMIT 20
            """)

    if not rows:

        await message.reply_text("История заявок пуста.")
        return

    lines = ["📚 ИСТОРИЯ ЗАЯВОК\n"]

    for row in rows:

        status_names = {
            "pending": "⏳ Ожидает",
            "paid": "✅ Выплачено",
            "rejected": "❌ Отклонено",
        }

        status = status_names.get(
            row["status"],
            row["status"],
        )

        lines.append(
            f"№{row['id']} | {row['user_id']}\n"
            f"{row['amount']} ⭐ | {status}\n"
            f"{row['created_at']}\n"
        )

    await message.reply_text("\n".join(lines))


# =====================================================
# ADMIN: USER SEARCH
# =====================================================

async def user_info(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 1:

        await update.message.reply_text(
            "Использование:\n/user TELEGRAM_ID"
        )
        return

    try:
        target_id = int(context.args[0])
    except ValueError:

        await update.message.reply_text("Некорректный Telegram ID.")
        return

    async with db.acquire() as conn:

        user = await conn.fetchrow("""
            SELECT *
            FROM users
            WHERE user_id = $1
        """, target_id)

        if not user:

            await update.message.reply_text("Пользователь не найден.")
            return

        referrals = await conn.fetchval("""
            SELECT COUNT(*)
            FROM referral_rewards
            WHERE inviter_id = $1
        """, target_id)

        withdrawals = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE user_id = $1
        """, target_id)

    await update.message.reply_text(
        "👤 ИНФОРМАЦИЯ О ПОЛЬЗОВАТЕЛЕ\n\n"
        f"ID: {user['user_id']}\n"
        f"Username: @{user['username'] or 'не указан'}\n"
        f"Баланс: {user['balance']} ⭐\n"
        f"Пригласил: {user['invited_by'] or 'нет'}\n"
        f"Подтверждённых друзей: {referrals}\n"
        f"Награда получена: {'да' if user['rewarded'] else 'нет'}\n"
        f"Заявок на вывод: {withdrawals}\n"
        f"Регистрация: {user['created_at']}"
    )


# =====================================================
# ADMIN PANEL
# =====================================================

async def admin(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    async with db.acquire() as conn:

        users = await conn.fetchval("""
            SELECT COUNT(*) FROM users
        """)

        pending = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE status = 'pending'
        """)

        balance = await conn.fetchval("""
            SELECT COALESCE(SUM(balance), 0)
            FROM users
        """)

        referrals = await conn.fetchval("""
            SELECT COUNT(*)
            FROM referral_rewards
        """)

        paid = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE status = 'paid'
        """)

        rejected = await conn.fetchval("""
            SELECT COUNT(*)
            FROM withdrawals
            WHERE status = 'rejected'
        """)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "💸 Заявки на вывод",
                callback_data="admin_withdrawals",
            )
        ],
        [
            InlineKeyboardButton(
                "📚 История заявок",
                callback_data="admin_history",
            )
        ],
    ])

    await update.message.reply_text(
        "⭐ STAR REFERRAL — ADMIN\n\n"
        f"👤 Пользователей: {users}\n"
        f"👥 Подтверждённых рефералов: {referrals}\n"
        f"📥 Ожидают вывода: {pending}\n"
        f"✅ Выплаченных заявок: {paid}\n"
        f"❌ Отклонённых заявок: {rejected}\n"
        f"💰 Общий баланс: {balance} ⭐\n\n"
        "Команды:\n"
        "/user ID — найти пользователя\n"
        "/addstars ID СУММА — начислить звёзды\n"
        "/history — история заявок\n"
        "/history ID — заявки пользователя",
        reply_markup=keyboard,
    )


# =====================================================
# ADMIN: ADD STARS
# =====================================================

async def addstars(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 2:

        await update.message.reply_text(
            "Использование:\n"
            "/addstars USER_ID AMOUNT\n\n"
            "Пример:\n"
            "/addstars 123456789 10"
        )
        return

    try:

        target_id = int(context.args[0])
        amount = int(context.args[1])

        if amount <= 0:
            raise ValueError

    except ValueError:

        await update.message.reply_text(
            "Укажи корректный ID и положительную сумму."
        )
        return

    async with db.acquire() as conn:

        async with conn.transaction():

            result = await conn.fetchrow("""
                UPDATE users
                SET balance = balance + $1
                WHERE user_id = $2
                RETURNING balance
            """, amount, target_id)

            if not result:

                await update.message.reply_text(
                    "Пользователь не найден."
                )
                return

            await conn.execute("""
                INSERT INTO balance_transactions (
                    user_id,
                    amount,
                    transaction_type,
                    description
                )
                VALUES ($1, $2, 'admin_credit', $3)
            """, target_id, amount, "Начисление администратором")

    await update.message.reply_text(
        f"✅ Начислено {amount} ⭐ пользователю {target_id}.\n"
        f"Новый баланс: {result['balance']} ⭐"
    )

    try:

        await bot_app.bot.send_message(
            target_id,
            f"🎁 Администратор начислил тебе {amount} ⭐."
        )

    except TelegramError:
        log.warning("Could not notify user %s", target_id)


# =====================================================
# ADMIN: HISTORY COMMAND
# =====================================================

async def history_command(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    target_id = None

    if context.args:

        try:
            target_id = int(context.args[0])
        except ValueError:

            await update.message.reply_text(
                "Укажи корректный Telegram ID."
            )
            return

    await show_withdrawal_history(
        update.message,
        target_id,
    )

# =====================================================
# TASKS
# =====================================================

INSTAGRAM_URL = "https://www.instagram.com/kirill__sv123/"
TIKTOK_URL = "https://www.tiktok.com/@kirill_sviridov_123"

async def show_tasks(query):

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📸 Подписаться на Instagram",
                url=INSTAGRAM_URL,
            )
        ],
        [
            InlineKeyboardButton(
                "✅ Проверить Instagram",
                callback_data="task_instagram",
            )
        ],
        [
            InlineKeyboardButton(
                "🎵 Подписаться на TikTok",
                url=TIKTOK_URL,
            )
        ],
        [
            InlineKeyboardButton(
                "✅ Проверить TikTok",
                callback_data="task_tiktok",
            )
        ],
        [
            InlineKeyboardButton(
                "🎁 Забрать ежедневный бонус",
                callback_data="task_daily",
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Главное меню",
                callback_data="refresh",
            )
        ],
    ])

    await query.message.reply_text(
        "🎯 ЗАДАНИЯ STAR REFERRAL\n\n"
        "📸 Instagram — 5 ⭐\n"
        "🎵 TikTok — 5 ⭐\n"
        "🎁 Ежедневный вход — 2 ⭐\n\n"
        "Выполняй задания и получай награды!",
        reply_markup=keyboard,
    )
# =====================================================
# BOT BUTTONS
# =====================================================

async def buttons(update, context):

    query = update.callback_query
    user_id = query.from_user.id
    action = query.data

    try:
        await query.answer()
    except BadRequest:
        pass

    if action in ("check", "refresh"):

        await show_menu(update, context)
        return

    if action == "invite":

        username = (await bot_app.bot.get_me()).username

        link = f"https://t.me/{username}?start=ref_{user_id}"

        await query.message.reply_text(
            "👥 Твоя реферальная ссылка:\n\n"
            f"{link}\n\n"
            f"За каждого подтверждённого друга — {REWARD} ⭐."
        )
        return

    if action == "withdraw":

        async with db.acquire() as conn:

            balance = await conn.fetchval("""
                SELECT balance
                FROM users
                WHERE user_id = $1
            """, user_id)

        if not balance or balance < MIN_WITHDRAW:

            await query.message.reply_text(
                f"Недостаточно звёзд.\n"
                f"Минимальный вывод — {MIN_WITHDRAW} ⭐."
            )
            return

        await request_withdrawal_amount(
            query.message,
            context,
        )
        return

    if action == "admin_withdrawals":

        if user_id != ADMIN_ID:
            return

        await show_pending_withdrawals(query.message)
        return

    if action == "admin_history":

        if user_id != ADMIN_ID:
            return

        await show_withdrawal_history(query.message)
        return

    if action.startswith(("paid_", "reject_")):

        if user_id != ADMIN_ID:
            return

        try:
            request_id = int(action.split("_", 1)[1])
        except ValueError:
            return

        status = (
            "paid"
            if action.startswith("paid_")
            else "rejected"
        )

        async with db.acquire() as conn:

            async with conn.transaction():

                request = await conn.fetchrow("""
                    SELECT *
                    FROM withdrawals
                    WHERE id = $1
                      AND status = 'pending'
                    FOR UPDATE
                """, request_id)

                if not request:

                    await query.message.reply_text(
                        "⚠️ Эта заявка уже обработана."
                    )
                    return

                await conn.execute("""
                    UPDATE withdrawals
                    SET status = $1
                    WHERE id = $2
                """, status, request_id)

                if status == "rejected":

                    await conn.execute("""
                        UPDATE users
                        SET balance = balance + $1
                        WHERE user_id = $2
                    """, request["amount"], request["user_id"])

                    await conn.execute("""
                        INSERT INTO balance_transactions (
                            user_id,
                            amount,
                            transaction_type,
                            description,
                            related_id
                        )
                        VALUES ($1, $2, 'withdrawal_refund', $3, $4)
                    """,
                        request["user_id"],
                        request["amount"],
                        "Возврат отклонённой заявки",
                        request_id,
                    )

        try:

            if status == "paid":

                await bot_app.bot.send_message(
                    request["user_id"],
                    f"✅ Заявка №{request_id} отмечена как выплаченная."
                )

            else:

                await bot_app.bot.send_message(
                    request["user_id"],
                    f"❌ Заявка №{request_id} отклонена.\n"
                    "Звёзды возвращены на баланс."
                )

        except TelegramError:
            log.exception("User notification failed")

        await query.message.reply_text(
            f"Заявка №{request_id}: "
            f"{'выплачена' if status == 'paid' else 'отклонена'}."
        )
        return


# =====================================================
# MINI APP AUTH
# =====================================================

def verify_telegram_data(init_data):

    if not init_data:
        return None

    try:

        values = dict(
            parse_qsl(
                init_data,
                keep_blank_values=True,
            )
        )

        received_hash = values.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(values.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            TOKEN.encode(),
            hashlib.sha256,
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash,
        ):
            return None

        auth_date = int(values.get("auth_date", "0"))
        now = int(time.time())

        if auth_date > now + 60:
            return None

        if now - auth_date > 86400:
            return None

        user = json.loads(values["user"])

        if user.get("is_bot") or not user.get("id"):
            return None

        return user

    except (ValueError, KeyError, TypeError):
        return None


#
# =====================================================
# CORS
# =====================================================

def cors_headers():
    return {
        "Access-Control-Allow-Origin": FRONTEND_URL,
        "Access-Control-Allow-Headers": (
            "Content-Type, X-Telegram-Init-Data"
        ),
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def api_json(data, status=200):
    return web.json_response(
        data,
        status=status,
        headers=cors_headers(),
    )


# =====================================================
# MINI APP ACCOUNT API
# =====================================================

async def api_me(request):

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=cors_headers(),
        )

    try:
        init_data = request.headers.get(
            "X-Telegram-Init-Data",
            "",
        )

        user = verify_telegram_data(init_data)

        if not user:
            return api_json(
                {"success": False, "error": "Unauthorized"},
                status=401,
            )

        user_id = int(user["id"])

        telegram_user = type(
            "TelegramUser",
            (),
            {
                "id": user_id,
                "username": user.get("username"),
                "is_bot": False,
            },
        )()

        await register_user(telegram_user)

        async with db.acquire() as conn:

            row = await conn.fetchrow("""
                SELECT
                    balance,
                    (
                        SELECT COUNT(*)
                        FROM referral_rewards
                        WHERE inviter_id = $1
                    ) AS friends
                FROM users
                WHERE user_id = $1
            """, user_id)

            if not row:
                return api_json(
                    {
                        "success": False,
                        "error": "User not found",
                    },
                    status=404,
                )

            earned = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0)
                FROM referral_rewards
                WHERE inviter_id = $1
            """, user_id)

        return api_json({
            "success": True,
            "balance": int(row["balance"] or 0),
            "friends": int(row["friends"] or 0),
            "earned": int(earned or 0),
            "username": (
                user.get("username")
                or user.get("first_name")
                or "Пользователь"
            ),
            "min_withdraw": MIN_WITHDRAW,
        })

    except Exception:
        log.exception("MINI APP API_ME ERROR")

        return api_json(
            {
                "success": False,
                "error": "Ошибка загрузки аккаунта",
            },
            status=500,
        )


# =====================================================
# MINI APP WITHDRAW API
# =====================================================

async def api_withdraw(request):

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=cors_headers(),
        )

    try:
        init_data = request.headers.get(
            "X-Telegram-Init-Data",
            "",
        )

        user = verify_telegram_data(init_data)

        if not user:
            return api_json(
                {
                    "success": False,
                    "error": "Unauthorized",
                },
                status=401,
            )

        user_id = int(user["id"])

        amount = MIN_WITHDRAW

        if request.can_read_body:
            body = await request.json()

            if not isinstance(body, dict):
                return api_json(
                    {
                        "success": False,
                        "error": "Некорректный запрос",
                    },
                    status=400,
                )

            if "amount" in body:
                raw_amount = body["amount"]

                if isinstance(raw_amount, bool):
                    raise ValueError("Invalid amount")

                amount = int(raw_amount)

        if amount < MIN_WITHDRAW:
            return api_json(
                {
                    "success": False,
                    "error": (
                        f"Минимальный вывод — {MIN_WITHDRAW} ⭐"
                    ),
                },
                status=400,
            )

        request_id = await create_withdrawal(
            user_id,
            amount,
        )

        if not request_id:
            return api_json(
                {
                    "success": False,
                    "error": "Недостаточно звёзд на балансе",
                },
                status=400,
            )

        await notify_admin(
            request_id,
            user_id,
            amount,
        )

        return api_json({
            "success": True,
            "request_id": request_id,
            "amount": amount,
            "message": "Заявка принята",
        })

    except (ValueError, TypeError):
        return api_json(
            {
                "success": False,
                "error": "Укажи корректную сумму",
            },
            status=400,
        )

    except Exception:
        log.exception("MINI APP API_WITHDRAW ERROR")

        return api_json(
            {
                "success": False,
                "error": "Ошибка создания заявки",
            },
            status=500,
        )

# =====================================================
# TELEGRAM WEBHOOK
# =====================================================

async def webhook(request):

    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    )

    if not secret or not hmac.compare_digest(
        secret,
        WEBHOOK_SECRET,
    ):
        raise web.HTTPForbidden()

    try:

        data = await request.json()

        update = Update.de_json(
            data,
            bot_app.bot,
        )

        await bot_app.update_queue.put(update)

    except Exception:

        log.exception("Webhook update error")
        raise web.HTTPBadRequest()

    return web.Response(text="OK")


# =====================================================
# HEALTH CHECK
# =====================================================

async def health(request):

    return web.Response(
        text="STAR REFERRAL OK"
    )


# =====================================================
# START SERVER
# =====================================================

async def main():

    await init_db()

    bot_app.add_handler(
        CommandHandler("start", home)
    )

    bot_app.add_handler(
        CommandHandler("admin", admin)
    )

    bot_app.add_handler(
        CommandHandler("addstars", addstars)
    )

    bot_app.add_handler(
        CommandHandler("user", user_info)
    )

    bot_app.add_handler(
        CommandHandler("history", history_command)
    )

    bot_app.add_handler(
        CallbackQueryHandler(buttons)
    )

    bot_app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_withdrawal_amount,
        )
    )

    await bot_app.initialize()
    await bot_app.start()

    app = web.Application()

    app.router.add_get("/", health)

    app.router.add_route(
        "*",
        "/api/me",
        api_me,
    )

    app.router.add_route(
        "*",
        "/api/withdraw",
        api_withdraw,
    )

    app.router.add_post(
        "/telegram-webhook",
        webhook,
    )

    runner = web.AppRunner(app)

    await runner.setup()

    port = int(
        os.environ.get("PORT", "10000")
    )

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port,
    )

    await site.start()

    await bot_app.bot.set_webhook(
        url=f"{PUBLIC_URL}/telegram-webhook",
        secret_token=WEBHOOK_SECRET,
    )

    log.info("STAR REFERRAL 2.0 started")

    try:

        await asyncio.Event().wait()

    finally:

        # Не удаляем webhook при перезапуске Render.
        await runner.cleanup()

        await bot_app.stop()
        await bot_app.shutdown()

        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
