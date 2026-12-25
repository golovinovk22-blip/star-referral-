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

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters,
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

# ВАЖНО: задайте WEBHOOK_SECRET в Render как постоянную переменную.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
if not WEBHOOK_SECRET:
    WEBHOOK_SECRET = secrets.token_urlsafe(32)
    log.warning("WEBHOOK_SECRET is not set; webhook secret will change on restart.")

REWARD = 3
MIN_WITHDRAW = 15
INSTAGRAM_REWARD = 5
TIKTOK_REWARD = 5
DAILY_REWARD = 2

INSTAGRAM_URL = "https://www.instagram.com/kirill__sv123/"
TIKTOK_URL = "https://www.tiktok.com/@kirill_sviridov_123"

bot_app = Application.builder().token(TOKEN).build()
db = None


# =====================================================
# DATABASE
# =====================================================

async def init_db():
    global db
    db = await asyncpg.create_pool(
        DATABASE_URL, ssl="require", min_size=1, max_size=5,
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
        """)
        await conn.execute("""
            ALTER TABLE withdrawals
            ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending'
        """)
        await conn.execute("""
            ALTER TABLE withdrawals
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_rewards (
                referred_user_id BIGINT PRIMARY KEY,
                inviter_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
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
            CREATE TABLE IF NOT EXISTS daily_rewards (
                user_id BIGINT NOT NULL,
                reward_date DATE NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, reward_date)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_claims (
                user_id BIGINT NOT NULL,
                task_key TEXT NOT NULL,
                reward INTEGER NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, task_key)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_submissions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                task_key TEXT NOT NULL,
                file_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ DEFAULT NOW(),
                reviewed_at TIMESTAMPTZ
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
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_task_submissions_status
            ON task_submissions(status)
        """)

        # Фиксируем уже выданные реферальные награды, не начисляя их повторно.
        await conn.execute("""
            INSERT INTO referral_rewards (referred_user_id, inviter_id, amount)
            SELECT user_id, invited_by, $1
            FROM users
            WHERE rewarded = TRUE
              AND invited_by IS NOT NULL
              AND invited_by <> user_id
            ON CONFLICT (referred_user_id) DO NOTHING
        """, REWARD)

    log.info("Database initialized")


# =====================================================
# USERS / SUBSCRIPTION / REFERRALS
# =====================================================

async def register_user(user, inviter=None):
    if not user or user.is_bot:
        return
    if inviter == user.id:
        inviter = None

    async with db.acquire() as conn:
        if inviter:
            exists = await conn.fetchval(
                "SELECT 1 FROM users WHERE user_id = $1", inviter
            )
            if not exists:
                inviter = None

        await conn.execute("""
            INSERT INTO users (user_id, username, invited_by)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO NOTHING
        """, user.id, user.username, inviter)
        await conn.execute("""
            UPDATE users SET username = $1 WHERE user_id = $2
        """, user.username, user.id)


async def is_subscribed(user_id):
    try:
        member = await bot_app.bot.get_chat_member(CHANNEL_ID, user_id)
        return (
            member.status in ("creator", "administrator", "member")
            or (member.status == "restricted" and member.is_member)
        )
    except (Forbidden, TelegramError):
        log.exception("Subscription check failed for %s", user_id)
        return False


async def confirm_referral(user_id):
    async with db.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow("""
                SELECT invited_by, rewarded
                FROM users WHERE user_id = $1 FOR UPDATE
            """, user_id)
            if not user or user["rewarded"]:
                return False

            inviter = user["invited_by"]
            if not inviter or inviter == user_id:
                await conn.execute(
                    "UPDATE users SET subscribed = TRUE WHERE user_id = $1",
                    user_id,
                )
                return False

            inviter_exists = await conn.fetchval(
                "SELECT 1 FROM users WHERE user_id = $1", inviter
            )
            if not inviter_exists:
                await conn.execute(
                    "UPDATE users SET subscribed = TRUE WHERE user_id = $1",
                    user_id,
                )
                return False

            inserted = await conn.fetchval("""
                INSERT INTO referral_rewards (referred_user_id, inviter_id, amount)
                VALUES ($1, $2, $3)
                ON CONFLICT (referred_user_id) DO NOTHING
                RETURNING referred_user_id
            """, user_id, inviter, REWARD)

            if inserted:
                await conn.execute(
                    "UPDATE users SET balance = balance + $1 WHERE user_id = $2",
                    REWARD, inviter,
                )
                await conn.execute("""
                    INSERT INTO balance_transactions
                    (user_id, amount, transaction_type, description, related_id)
                    VALUES ($1, $2, 'referral', $3, $4)
                """, inviter, REWARD, "Награда за реферала", user_id)

            await conn.execute("""
                UPDATE users SET rewarded = TRUE, subscribed = TRUE
                WHERE user_id = $1
            """, user_id)
            return bool(inserted)


# =====================================================
# MENUS
# =====================================================

async def show_menu(update, context):
    user = update.effective_user
    if not user:
        return

    subscribed = await is_subscribed(user.id)
    if not subscribed:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📢 Подписаться на канал", url=CHANNEL_URL)],
            [InlineKeyboardButton("🔄 Проверить подписку", callback_data="check")],
        ])
        await send_or_edit(
            update,
            "⭐ STAR REFERRAL\n\nЧтобы пользоваться ботом, подпишись на наш Telegram-канал, затем нажми «Проверить подписку».",
            keyboard,
        )
        return

    await confirm_referral(user.id)
    async with db.acquire() as conn:
        balance = await conn.fetchval(
            "SELECT balance FROM users WHERE user_id = $1", user.id
        ) or 0
        friends = await conn.fetchval(
            "SELECT COUNT(*) FROM referral_rewards WHERE inviter_id = $1",
            user.id,
        )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Пригласить друзей", callback_data="invite")],
        [InlineKeyboardButton("🎯 Задания", callback_data="tasks")],
        [InlineKeyboardButton("💸 Вывести звёзды", callback_data="withdraw")],
        [InlineKeyboardButton("🔄 Обновить", callback_data="refresh")],
    ])
    await send_or_edit(
        update,
        f"⭐ STAR REFERRAL\n\n"
        f"💰 Баланс: {balance} ⭐\n"
        f"👥 Подтверждённых друзей: {friends}\n\n"
        f"За каждого приглашённого друга начисляется {REWARD} ⭐.",
        keyboard,
    )


async def send_or_edit(update, text, markup=None):
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text, reply_markup=markup
            )
        except BadRequest:
            await update.callback_query.message.reply_text(
                text, reply_markup=markup
            )
    else:
        await update.effective_message.reply_text(text, reply_markup=markup)


async def show_tasks(query):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📸 Подписаться на Instagram", url=INSTAGRAM_URL)],
        [InlineKeyboardButton("✅ Отправить скриншот Instagram", callback_data="submit_instagram")],
        [InlineKeyboardButton("🎵 Подписаться на TikTok", url=TIKTOK_URL)],
        [InlineKeyboardButton("✅ Отправить скриншот TikTok", callback_data="submit_tiktok")],
        [InlineKeyboardButton("🎁 Забрать ежедневный бонус", callback_data="task_daily")],
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="refresh")],
    ])
    await query.message.reply_text(
        "🎯 ЗАДАНИЯ STAR REFERRAL\n\n"
        f"📸 Instagram — {INSTAGRAM_REWARD} ⭐\n"
        f"🎵 TikTok — {TIKTOK_REWARD} ⭐\n"
        f"🎁 Ежедневный вход — {DAILY_REWARD} ⭐\n\n"
        "Для Instagram и TikTok отправь скриншот подтверждения. "
        "Награда будет начислена после проверки администратором.",
        reply_markup=keyboard,
    )


# =====================================================
# START / DAILY REWARD / TASK SUBMISSIONS
# =====================================================

async def home(update, context):
    user = update.effective_user
    if not user:
        return
    inviter = None
    if context.args and context.args[0].startswith("ref_"):
        try:
            inviter = int(context.args[0][4:])
        except ValueError:
            inviter = None
    await register_user(user, inviter)
    await show_menu(update, context)


async def give_daily_reward(user_id):
    async with db.acquire() as conn:
        async with conn.transaction():
            claimed = await conn.fetchval("""
                INSERT INTO daily_rewards (user_id, reward_date, amount)
                VALUES ($1, CURRENT_DATE, $2)
                ON CONFLICT (user_id, reward_date) DO NOTHING
                RETURNING user_id
            """, user_id, DAILY_REWARD)
            if not claimed:
                return False
            await conn.execute(
                "UPDATE users SET balance = balance + $1 WHERE user_id = $2",
                DAILY_REWARD, user_id,
            )
            await conn.execute("""
                INSERT INTO balance_transactions
                (user_id, amount, transaction_type, description)
                VALUES ($1, $2, 'daily_reward', 'Ежедневный бонус')
            """, user_id, DAILY_REWARD)
            return True


async def handle_task_photo(update, context):
    task_key = context.user_data.get("awaiting_task")
    if not task_key:
        return

    user_id = update.effective_user.id
    photo = update.message.photo[-1]
    context.user_data.pop("awaiting_task", None)

    async with db.acquire() as conn:
        already = await conn.fetchval("""
            SELECT 1 FROM task_claims WHERE user_id = $1 AND task_key = $2
        """, user_id, task_key)
        pending = await conn.fetchval("""
            SELECT 1 FROM task_submissions
            WHERE user_id = $1 AND task_key = $2 AND status = 'pending'
        """, user_id, task_key)
        if already:
            await update.message.reply_text("Эта награда уже была получена.")
            return
        if pending:
            await update.message.reply_text("Твой скриншот уже ожидает проверки администратора.")
            return
        submission_id = await conn.fetchval("""
            INSERT INTO task_submissions (user_id, task_key, file_id)
            VALUES ($1, $2, $3)
            RETURNING id
        """, user_id, task_key, photo.file_id)

    task_name = "Instagram" if task_key == "instagram" else "TikTok"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Одобрить", callback_data=f"taskapprove_{submission_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"taskreject_{submission_id}"),
    ]])
    try:
        await bot_app.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo.file_id,
            caption=f"📩 Проверка задания №{submission_id}\n"
                    f"Пользователь: {user_id}\nЗадание: {task_name}",
            reply_markup=keyboard,
        )
    except TelegramError:
        log.exception("Could not send task submission to admin")
        await update.message.reply_text(
            "Скриншот сохранён, но уведомить администратора не удалось. Попробуй позже."
        )
        return

    await update.message.reply_text(
        "✅ Скриншот отправлен администратору. После проверки ты получишь уведомление."
    )


async def review_task(query, submission_id, approve):
    async with db.acquire() as conn:
        async with conn.transaction():
            submission = await conn.fetchrow("""
                SELECT * FROM task_submissions
                WHERE id = $1 AND status = 'pending'
                FOR UPDATE
            """, submission_id)
            if not submission:
                await query.message.reply_text("Эта заявка уже обработана или не найдена.")
                return

            user_id = submission["user_id"]
            task_key = submission["task_key"]
            reward = INSTAGRAM_REWARD if task_key == "instagram" else TIKTOK_REWARD

            if approve:
                claimed = await conn.fetchval("""
                    INSERT INTO task_claims (user_id, task_key, reward)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (user_id, task_key) DO NOTHING
                    RETURNING user_id
                """, user_id, task_key, reward)
                if claimed:
                    await conn.execute(
                        "UPDATE users SET balance = balance + $1 WHERE user_id = $2",
                        reward, user_id,
                    )
                    await conn.execute("""
                        INSERT INTO balance_transactions
                        (user_id, amount, transaction_type, description, related_id)
                        VALUES ($1, $2, 'social_task', $3, $4)
                    """, user_id, reward, f"Задание {task_key}", submission_id)

            new_status = "approved" if approve else "rejected"
            await conn.execute("""
                UPDATE task_submissions
                SET status = $1, reviewed_at = NOW()
                WHERE id = $2
            """, new_status, submission_id)

    try:
        if approve:
            await bot_app.bot.send_message(
                user_id, f"🎉 Задание подтверждено! Начислено {reward} ⭐."
            )
        else:
            await bot_app.bot.send_message(
                user_id, "❌ Скриншот отклонён. Проверь подписку и отправь новый."
            )
    except TelegramError:
        log.exception("Could not notify user about task review")

    await query.message.reply_text(
        f"Заявка на задание №{submission_id}: "
        f"{'одобрена' if approve else 'отклонена'}."
    )


# =====================================================
# WITHDRAWALS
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
                UPDATE users SET balance = balance - $1
                WHERE user_id = $2 AND balance >= $1
                RETURNING balance
            """, amount, user_id)
            if not row:
                return None

            request_id = await conn.fetchval("""
                INSERT INTO withdrawals (user_id, amount, status)
                VALUES ($1, $2, 'pending') RETURNING id
            """, user_id, amount)
            await conn.execute("""
                INSERT INTO balance_transactions
                (user_id, amount, transaction_type, description, related_id)
                VALUES ($1, $2, 'withdrawal', 'Заявка на вывод', $3)
            """, user_id, -amount, request_id)
            return request_id


async def notify_admin(request_id, user_id, amount):
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Выплачено", callback_data=f"paid_{request_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"reject_{request_id}"),
    ]])
    try:
        await bot_app.bot.send_message(
            ADMIN_ID,
            f"📥 Новая заявка №{request_id}\n\n"
            f"👤 Пользователь: {user_id}\n💰 Сумма: {amount} ⭐",
            reply_markup=keyboard,
        )
    except TelegramError:
        log.exception("Admin notification failed")


async def request_withdrawal_amount(message, context):
    context.user_data["awaiting_withdrawal_amount"] = True
    await message.reply_text(
        f"💸 Введи сумму для вывода.\n\nМинимум: {MIN_WITHDRAW} ⭐"
    )


async def receive_text(update, context):
    if not context.user_data.get("awaiting_withdrawal_amount"):
        return
    context.user_data["awaiting_withdrawal_amount"] = False
    value = (update.effective_message.text or "").strip()
    try:
        amount = int(value)
    except ValueError:
        await update.effective_message.reply_text("❌ Введи сумму целым числом.")
        return
    if amount < MIN_WITHDRAW:
        await update.effective_message.reply_text(
            f"❌ Минимальный вывод — {MIN_WITHDRAW} ⭐."
        )
        return

    request_id = await create_withdrawal(update.effective_user.id, amount)
    if not request_id:
        await update.effective_message.reply_text("❌ Недостаточно звёзд на балансе.")
        return

    await update.effective_message.reply_text(
        f"✅ Заявка №{request_id} принята.\nСумма: {amount} ⭐\nОжидай проверки администратором."
    )
    await notify_admin(request_id, update.effective_user.id, amount)


async def show_pending_withdrawals(message):
    async with db.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, user_id, amount, created_at FROM withdrawals
            WHERE status = 'pending' ORDER BY created_at ASC LIMIT 30
        """)
    if not rows:
        await message.reply_text("📭 Ожидающих заявок нет.")
        return
    await message.reply_text(f"💸 ОЖИДАЮЩИЕ ЗАЯВКИ: {len(rows)}")
    for row in rows:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Выплачено", callback_data=f"paid_{row['id']}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"reject_{row['id']}"),
        ]])
        await message.reply_text(
            f"📥 Заявка №{row['id']}\n👤 ID: {row['user_id']}\n"
            f"💰 Сумма: {row['amount']} ⭐\n📅 {row['created_at']}",
            reply_markup=keyboard,
        )


async def show_withdrawal_history(message, target_id=None):
    async with db.acquire() as conn:
        if target_id:
            rows = await conn.fetch("""
                SELECT id, user_id, amount, status, created_at
                FROM withdrawals WHERE user_id = $1
                ORDER BY created_at DESC LIMIT 20
            """, target_id)
        else:
            rows = await conn.fetch("""
                SELECT id, user_id, amount, status, created_at
                FROM withdrawals ORDER BY created_at DESC LIMIT 20
            """)
    if not rows:
        await message.reply_text("История заявок пуста.")
        return
    labels = {"pending": "⏳ Ожидает", "paid": "✅ Выплачено", "rejected": "❌ Отклонено"}
    lines = ["📚 ИСТОРИЯ ЗАЯВОК\n"]
    for row in rows:
        lines.append(
            f"№{row['id']} | {row['user_id']}\n"
            f"{row['amount']} ⭐ | {labels.get(row['status'], row['status'])}\n"
            f"{row['created_at']}\n"
        )
    await message.reply_text("\n".join(lines))


# =====================================================
# ADMIN COMMANDS
# =====================================================

async def admin(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    async with db.acquire() as conn:
        users = await conn.fetchval("SELECT COUNT(*) FROM users")
        pending = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='pending'")
        balance = await conn.fetchval("SELECT COALESCE(SUM(balance), 0) FROM users")
        referrals = await conn.fetchval("SELECT COUNT(*) FROM referral_rewards")
        paid = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='paid'")
        rejected = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='rejected'")
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("💸 Заявки на вывод", callback_data="admin_withdrawals")],
        [InlineKeyboardButton("📚 История заявок", callback_data="admin_history")],
    ])
    await update.message.reply_text(
        "⭐ STAR REFERRAL — ADMIN\n\n"
        f"👤 Пользователей: {users}\n👥 Подтверждённых рефералов: {referrals}\n"
        f"📥 Ожидают вывода: {pending}\n✅ Выплачено: {paid}\n"
        f"❌ Отклонено: {rejected}\n💰 Общий баланс: {balance} ⭐\n\n"
        "/user ID — найти пользователя\n/addstars ID СУММА — начислить звёзды\n"
        "/history — история заявок\n/history ID — заявки пользователя",
        reply_markup=keyboard,
    )


async def user_info(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    if len(context.args) != 1:
        await update.message.reply_text("Использование: /user TELEGRAM_ID")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Некорректный Telegram ID.")
        return
    async with db.acquire() as conn:
        user = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", target_id)
        if not user:
            await update.message.reply_text("Пользователь не найден.")
            return
        referrals = await conn.fetchval(
            "SELECT COUNT(*) FROM referral_rewards WHERE inviter_id=$1", target_id
        )
        withdrawals = await conn.fetchval(
            "SELECT COUNT(*) FROM withdrawals WHERE user_id=$1", target_id
        )
    await update.message.reply_text(
        "👤 ИНФОРМАЦИЯ О ПОЛЬЗОВАТЕЛЕ\n\n"
        f"ID: {user['user_id']}\nUsername: @{user['username'] or 'не указан'}\n"
        f"Баланс: {user['balance']} ⭐\nПригласил: {user['invited_by'] or 'нет'}\n"
        f"Подтверждённых друзей: {referrals}\n"
        f"Награда получена: {'да' if user['rewarded'] else 'нет'}\n"
        f"Заявок на вывод: {withdrawals}\nРегистрация: {user['created_at']}"
    )


async def addstars(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    if len(context.args) != 2:
        await update.message.reply_text("Использование: /addstars USER_ID AMOUNT")
        return
    try:
        target_id, amount = int(context.args[0]), int(context.args[1])
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Укажи корректный ID и положительную сумму.")
        return
    async with db.acquire() as conn:
        async with conn.transaction():
            result = await conn.fetchrow("""
                UPDATE users SET balance=balance+$1
                WHERE user_id=$2 RETURNING balance
            """, amount, target_id)
            if not result:
                await update.message.reply_text("Пользователь не найден.")
                return
            await conn.execute("""
                INSERT INTO balance_transactions
                (user_id, amount, transaction_type, description)
                VALUES ($1, $2, 'admin_credit', 'Начисление администратором')
            """, target_id, amount)
    await update.message.reply_text(
        f"✅ Начислено {amount} ⭐ пользователю {target_id}.\n"
        f"Новый баланс: {result['balance']} ⭐"
    )
    try:
        await bot_app.bot.send_message(target_id, f"🎁 Администратор начислил тебе {amount} ⭐.")
    except TelegramError:
        log.warning("Could not notify user %s", target_id)


async def history_command(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    target_id = None
    if context.args:
        try:
            target_id = int(context.args[0])
        except ValueError:
            await update.message.reply_text("Укажи корректный Telegram ID.")
            return
    await show_withdrawal_history(update.message, target_id)


# =====================================================
# CALLBACKS
# =====================================================

async def buttons(update, context):
    query = update.callback_query
    user_id = query.from_user.id
    action = query.data or ""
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
            f"👥 Твоя реферальная ссылка:\n\n{link}\n\n"
            f"За каждого подтверждённого друга — {REWARD} ⭐."
        )
        return

    if action == "tasks":
        await show_tasks(query)
        return

    if action == "task_daily":
        if await give_daily_reward(user_id):
            await query.message.reply_text(
                f"🎁 Начислено {DAILY_REWARD} ⭐! Возвращайся завтра."
            )
        else:
            await query.message.reply_text("⏳ Сегодняшний бонус уже получен. Приходи завтра!")
        return

    if action in ("submit_instagram", "submit_tiktok"):
        task_key = "instagram" if action.endswith("instagram") else "tiktok"
        async with db.acquire() as conn:
            claimed = await conn.fetchval(
                "SELECT 1 FROM task_claims WHERE user_id=$1 AND task_key=$2",
                user_id, task_key,
            )
            pending = await conn.fetchval("""
                SELECT 1 FROM task_submissions
                WHERE user_id=$1 AND task_key=$2 AND status='pending'
            """, user_id, task_key)
        if claimed:
            await query.message.reply_text("Ты уже получил награду за это задание.")
        elif pending:
            await query.message.reply_text("Твой скриншот уже ожидает проверки.")
        else:
            context.user_data["awaiting_task"] = task_key
            await query.message.reply_text(
                "📷 Отправь следующим сообщением скриншот, подтверждающий подписку."
            )
        return

    if action.startswith(("taskapprove_", "taskreject_")):
        if user_id != ADMIN_ID:
            return
        try:
            submission_id = int(action.split("_", 1)[1])
        except ValueError:
            return
        await review_task(query, submission_id, action.startswith("taskapprove_"))
        return

    if action == "withdraw":
        async with db.acquire() as conn:
            balance = await conn.fetchval(
                "SELECT balance FROM users WHERE user_id=$1", user_id
            ) or 0
        if balance < MIN_WITHDRAW:
            await query.message.reply_text(
                f"Недостаточно звёзд. Минимальный вывод — {MIN_WITHDRAW} ⭐."
            )
            return
        await request_withdrawal_amount(query.message, context)
        return

    if action == "admin_withdrawals":
        if user_id == ADMIN_ID:
            await show_pending_withdrawals(query.message)
        return

    if action == "admin_history":
        if user_id == ADMIN_ID:
            await show_withdrawal_history(query.message)
        return

    if action.startswith(("paid_", "reject_")):
        if user_id != ADMIN_ID:
            return
        try:
            request_id = int(action.split("_", 1)[1])
        except ValueError:
            return
        status = "paid" if action.startswith("paid_") else "rejected"

        async with db.acquire() as conn:
            async with conn.transaction():
                request = await conn.fetchrow("""
                    SELECT * FROM withdrawals
                    WHERE id=$1 AND status='pending' FOR UPDATE
                """, request_id)
                if not request:
                    await query.message.reply_text("⚠️ Эта заявка уже обработана.")
                    return
                await conn.execute(
                    "UPDATE withdrawals SET status=$1 WHERE id=$2",
                    status, request_id,
                )
                if status == "rejected":
                    await conn.execute(
                        "UPDATE users SET balance=balance+$1 WHERE user_id=$2",
                        request["amount"], request["user_id"],
                    )
                    await conn.execute("""
                        INSERT INTO balance_transactions
                        (user_id, amount, transaction_type, description, related_id)
                        VALUES ($1, $2, 'withdrawal_refund', 'Возврат отклонённой заявки', $3)
                    """, request["user_id"], request["amount"], request_id)

        try:
            if status == "paid":
                await bot_app.bot.send_message(
                    request["user_id"],
                    f"✅ Заявка №{request_id} отмечена как выплаченная."
                )
            else:
                await bot_app.bot.send_message(
                    request["user_id"],
                    f"❌ Заявка №{request_id} отклонена. Звёзды возвращены на баланс."
                )
        except TelegramError:
            log.exception("User notification failed")
        await query.message.reply_text(
            f"Заявка №{request_id}: {'выплачена' if status == 'paid' else 'отклонена'}."
        )


# =====================================================
# MINI APP AUTH / API
# =====================================================

def verify_telegram_data(init_data):
    if not init_data:
        return None
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", None)
        if not received_hash:
            return None
        check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(values.items())
        )
        secret_key = hmac.new(
            b"WebAppData", TOKEN.encode(), hashlib.sha256
        ).digest()
        calculated_hash = hmac.new(
            secret_key, check_string.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return None
        auth_date = int(values.get("auth_date", "0"))
        now = int(time.time())
        if auth_date > now + 60 or now - auth_date > 86400:
            return None
        user = json.loads(values["user"])
        if user.get("is_bot") or not user.get("id"):
            return None
        return user
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def cors_headers():
    return {
        "Access-Control-Allow-Origin": FRONTEND_URL,
        "Access-Control-Allow-Headers": "Content-Type, X-Telegram-Init-Data",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def api_json(data, status=200):
    return web.json_response(data, status=status, headers=cors_headers())


async def api_me(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=cors_headers())
    try:
        user = verify_telegram_data(
            request.headers.get("X-Telegram-Init-Data", "")
        )
        if not user:
            return api_json({"success": False, "error": "Unauthorized"}, 401)

        user_id = int(user["id"])
        telegram_user = type("TelegramUser", (), {
            "id": user_id, "username": user.get("username"), "is_bot": False
        })()
        await register_user(telegram_user)

        async with db.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT balance,
                    (SELECT COUNT(*) FROM referral_rewards WHERE inviter_id=$1) AS friends
                FROM users WHERE user_id=$1
            """, user_id)
            earned = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0)
                FROM referral_rewards WHERE inviter_id=$1
            """, user_id)
        if not row:
            return api_json({"success": False, "error": "User not found"}, 404)
        return api_json({
            "success": True,
            "balance": int(row["balance"] or 0),
            "friends": int(row["friends"] or 0),
            "earned": int(earned or 0),
            "username": user.get("username") or user.get("first_name") or "Пользователь",
            "min_withdraw": MIN_WITHDRAW,
        })
    except Exception:
        log.exception("MINI APP API_ME ERROR")
        return api_json({"success": False, "error": "Ошибка загрузки аккаунта"}, 500)


async def api_withdraw(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=cors_headers())
    try:
        user = verify_telegram_data(
            request.headers.get("X-Telegram-Init-Data", "")
        )
        if not user:
            return api_json({"success": False, "error": "Unauthorized"}, 401)

        amount = MIN_WITHDRAW
        if request.can_read_body:
            body = await request.json()
            if not isinstance(body, dict):
                return api_json({"success": False, "error": "Некорректный запрос"}, 400)
            if "amount" in body:
                if isinstance(body["amount"], bool):
                    raise ValueError
                amount = int(body["amount"])
        if amount < MIN_WITHDRAW:
            return api_json({
                "success": False, "error": f"Минимальный вывод — {MIN_WITHDRAW} ⭐"
            }, 400)

        user_id = int(user["id"])
        request_id = await create_withdrawal(user_id, amount)
        if not request_id:
            return api_json({
                "success": False, "error": "Недостаточно звёзд на балансе"
            }, 400)
        await notify_admin(request_id, user_id, amount)
        return api_json({
            "success": True, "request_id": request_id,
            "amount": amount, "message": "Заявка принята"
        })
    except (ValueError, TypeError):
        return api_json({"success": False, "error": "Укажи корректную сумму"}, 400)
    except Exception:
        log.exception("MINI APP API_WITHDRAW ERROR")
        return api_json({"success": False, "error": "Ошибка создания заявки"}, 500)


# =====================================================
# WEBHOOK / SERVER
# =====================================================

async def webhook(request):
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not hmac.compare_digest(secret, WEBHOOK_SECRET):
        raise web.HTTPForbidden()
    try:
        data = await request.json()
        update = Update.de_json(data, bot_app.bot)
        await bot_app.update_queue.put(update)
    except Exception:
        log.exception("Webhook update error")
        raise web.HTTPBadRequest()
    return web.Response(text="OK")


async def health(request):
    return web.Response(text="STAR REFERRAL OK")


async def main():
    await init_db()

    bot_app.add_handler(CommandHandler("start", home))
    bot_app.add_handler(CommandHandler("admin", admin))
    bot_app.add_handler(CommandHandler("addstars", addstars))
    bot_app.add_handler(CommandHandler("user", user_info))
    bot_app.add_handler(CommandHandler("history", history_command))
    bot_app.add_handler(CallbackQueryHandler(buttons))

    # Фото обрабатываем отдельно; текст — только если пользователь вводит сумму вывода.
    bot_app.add_handler(MessageHandler(filters.PHOTO, handle_task_photo))
    bot_app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND, receive_text
    ))

    await bot_app.initialize()
    await bot_app.start()

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_route("*", "/api/me", api_me)
    app.router.add_route("*", "/api/withdraw", api_withdraw)
    app.router.add_post("/telegram-webhook", webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    await bot_app.bot.set_webhook(
        url=f"{PUBLIC_URL}/telegram-webhook",
        secret_token=WEBHOOK_SECRET,
    )
    log.info("STAR REFERRAL 2.0 started")

    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await bot_app.stop()
        await bot_app.shutdown()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
