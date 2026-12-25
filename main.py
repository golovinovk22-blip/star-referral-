import os
import asyncio
import logging
import secrets
import hashlib
import hmac
import json
import time

from urllib.parse import parse_qsl

import asyncpg

from aiohttp import web

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)

from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler
)


# =========================
# НАСТРОЙКИ
# =========================

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
CHANNEL_URL = os.environ["CHANNEL_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

PUBLIC_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")

WEBHOOK_SECRET = (
    os.getenv("WEBHOOK_SECRET")
    or secrets.token_urlsafe(32)
)

FRONTEND_URL = "https://golovinovk22-blip.github.io"

bot_app = Application.builder().token(TOKEN).build()

db = None


# =========================
# БАЗА ДАННЫХ
# =========================

async def async def init_db():
    global db

    log.info("Connecting to database...")

    db = await asyncpg.create_pool(
        DATABASE_URL,
        ssl="require"
    )

    async with db.acquire() as c:
        await c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance INTEGER NOT NULL DEFAULT 0,
                invited_by BIGINT,
                subscribed BOOLEAN NOT NULL DEFAULT FALSE,
                rewarded BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS withdrawals (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        database_name = await c.fetchval(
            "SELECT current_database()"
        )

        tables = await c.fetch("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
            ORDER BY table_name
        """)

    log.info("Database connected successfully")
    log.info("Database name: %s", database_name)
    log.info(
        "Public tables: %s",
        [row["table_name"] for row in tables]
    )


# =========================
# ПРОВЕРКА ПОДПИСКИ
# =========================

async def is_subscribed(user_id):
    try:
        member = await bot_app.bot.get_chat_member(
            CHANNEL_ID,
            user_id
        )

        return member.status in (
            "member",
            "administrator",
            "creator"
        )

    except Exception:
        log.exception("Membership check failed")
        return False


# =========================
# КОМАНДА START
# =========================

async def home(update, context):
    user = update.effective_user

    if not user or user.is_bot:
        return

    inviter = None

    if context.args and context.args[0].startswith("ref_"):
        try:
            candidate = int(context.args[0][4:])

            if candidate != user.id:
                inviter = candidate

        except ValueError:
            pass

    async with db.acquire() as c:
        await c.execute("""
            INSERT INTO users (
                user_id,
                username,
                invited_by
            )
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO NOTHING
        """, user.id, user.username, inviter)

        await c.execute("""
            UPDATE users
            SET username = $1
            WHERE user_id = $2
        """, user.username, user.id)

    await show_menu(update, context)


# =========================
# ГЛАВНОЕ МЕНЮ
# =========================

async def show_menu(update, context):
    user = update.effective_user

    if not await is_subscribed(user.id):

        keyboard = [
            [
                InlineKeyboardButton(
                    "Подписаться на канал",
                    url=CHANNEL_URL
                )
            ],
            [
                InlineKeyboardButton(
                    "Проверить подписку",
                    callback_data="check"
                )
            ]
        ]

        markup = InlineKeyboardMarkup(keyboard)

        message = (
            "⭐ STAR REFERRAL\n\n"
            "Для участия подпишись на наш канал.\n"
            "После подписки нажми «Проверить подписку»."
        )

        if update.callback_query:
            await update.callback_query.edit_message_text(
                message,
                reply_markup=markup
            )
        else:
            await update.message.reply_text(
                message,
                reply_markup=markup
            )

        return

    # Начисление награды за приглашённого друга
    async with db.acquire() as c:
        async with c.transaction():

            row = await c.fetchrow("""
                SELECT invited_by, rewarded
                FROM users
                WHERE user_id = $1
                FOR UPDATE
            """, user.id)

            if row and not row["rewarded"]:

                inviter = row["invited_by"]

                if inviter and inviter != user.id:
                    await c.execute("""
                        UPDATE users
                        SET balance = balance + 3
                        WHERE user_id = $1
                    """, inviter)

                await c.execute("""
                    UPDATE users
                    SET rewarded = TRUE,
                        subscribed = TRUE
                    WHERE user_id = $1
                """, user.id)

    async with db.acquire() as c:

        row = await c.fetchrow("""
            SELECT balance
            FROM users
            WHERE user_id = $1
        """, user.id)

        count = await c.fetchval("""
            SELECT COUNT(*)
            FROM users
            WHERE invited_by = $1
            AND rewarded = TRUE
        """, user.id)

    username = (await bot_app.bot.get_me()).username

    link = f"https://t.me/{username}?start=ref_{user.id}"

    keyboard = [
        [
            InlineKeyboardButton(
                "👥 Пригласить друзей",
                callback_data="invite"
            )
        ],
        [
            InlineKeyboardButton(
                "💰 Вывести звёзды",
                callback_data="withdraw"
            )
        ],
        [
            InlineKeyboardButton(
                "🔄 Обновить",
                callback_data="refresh"
            )
        ]
    ]

    text = (
        "⭐ STAR REFERRAL\n\n"
        f"💰 Баланс: {row['balance']} ⭐\n"
        f"👥 Приглашено: {count}\n"
        "🎁 Награда: 3 ⭐ за подтверждённого друга\n\n"
        "Приглашай друзей и получай награды!"
    )

    markup = InlineKeyboardMarkup(keyboard)

    if update.callback_query:
        await update.callback_query.edit_message_text(
            text,
            reply_markup=markup
        )
    else:
        await update.message.reply_text(
            text,
            reply_markup=markup
        )


# =========================
# КНОПКИ
# =========================

async def buttons(update, context):
    query = update.callback_query

    await query.answer()

    user_id = query.from_user.id
    action = query.data
    
    # АДМИН-ПАНЕЛЬ
    if action.startswith("admin_"):

        if user_id != ADMIN_ID:
            await query.message.reply_text("Нет доступа.")
            return

        # СТАТИСТИКА
        if action == "admin_stats":
            async with db.acquire() as c:
                users = await c.fetchval(
                    "SELECT COUNT(*) FROM users"
                )
                pending = await c.fetchval(
                    "SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'"
                )
                balance = await c.fetchval(
                    "SELECT COALESCE(SUM(balance), 0) FROM users"
                )

            await query.message.reply_text(
                "📊 СТАТИСТИКА\n\n"
                f"Пользователей: {users}\n"
                f"Ожидают выплаты: {pending}\n"
                f"Общий баланс: {balance} ⭐"
            )
            return

        # ПОСЛЕДНИЕ ПОЛЬЗОВАТЕЛИ
        if action == "admin_users":
            async with db.acquire() as c:
                rows = await c.fetch("""
                    SELECT user_id, username, balance
                    FROM users
                    ORDER BY created_at DESC
                    LIMIT 10
                """)

            result = "👥 ПОСЛЕДНИЕ ПОЛЬЗОВАТЕЛИ\n\n"

            for row in rows:
                name = row["username"] or "Без username"
                result += (
                    f"ID: {row['user_id']}\n"
                    f"Имя: @{name}\n"
                    f"Баланс: {row['balance']} ⭐\n\n"
                )

            await query.message.reply_text(
                result if rows else "Пользователей пока нет."
            )
            return

        # НАЧИСЛЕНИЕ ЗВЁЗД
        if action == "admin_add":
            await query.message.reply_text(
                "⭐ Для начисления используй команду:\n"
                "/addstars ID СУММА\n\n"
                "Например:\n"
                "/addstars 123456789 10"
            )
            return

        # ЗАЯВКИ НА ВЫВОД
        if action == "admin_withdrawals":
            async with db.acquire() as c:
                rows = await c.fetch("""
                    SELECT id, user_id, amount
                    FROM withdrawals
                    WHERE status = 'pending'
                    ORDER BY created_at ASC
                    LIMIT 10
                """)

            if not rows:
                await query.message.reply_text(
                    "💸 Ожидающих заявок нет."
                )
                return

            for row in rows:
                req_id = row["id"]

                keyboard = [[
                    InlineKeyboardButton(
                        "✅ Выплачено",
                        callback_data=f"paid_{req_id}"
                    ),
                    InlineKeyboardButton(
                        "❌ Отклонить",
                        callback_data=f"reject_{req_id}"
                    )
                ]]

                await query.message.reply_text(
                    f"Заявка №{req_id}\n"
                    f"Пользователь: {row['user_id']}\n"
                    f"Сумма: {row['amount']} ⭐",
                    reply_markup=InlineKeyboardMarkup(keyboard)
                )

            return


    if action in ("check", "refresh"):
        await show_menu(update, context)
        return

    # РЕФЕРАЛЬНАЯ ССЫЛКА
    if action == "invite":

        username = (await bot_app.bot.get_me()).username

        link = f"https://t.me/{username}?start=ref_{user_id}"

        await query.message.reply_text(
            f"Твоя реферальная ссылка:\n{link}\n\n"
            "За каждого подтверждённого друга "
            "начисляется 3 ⭐."
        )

        return

    # ВЫВОД
    if action == "withdraw":

        async with db.acquire() as c:
            row = await c.fetchrow("""
                SELECT balance
                FROM users
                WHERE user_id = $1
            """, user_id)

        if not row or row["balance"] < 15:
            await query.message.reply_text(
                "Минимальная сумма вывода — 15 ⭐."
            )
            return

        async with db.acquire() as c:
            async with c.transaction():

                row = await c.fetchrow("""
                    UPDATE users
                    SET balance = balance - 15
                    WHERE user_id = $1
                    AND balance >= 15
                    RETURNING balance
                """, user_id)

                if not row:
                    await query.message.reply_text(
                        "Недостаточно звёзд."
                    )
                    return

                req_id = await c.fetchval("""
                    INSERT INTO withdrawals (
                        user_id,
                        amount
                    )
                    VALUES ($1, 15)
                    RETURNING id
                """, user_id)

        await query.message.reply_text(
            f"Заявка №{req_id} на 15 ⭐ принята.\n"
            "Ожидай ручной проверки администратором."
        )

        keyboard = [[
            InlineKeyboardButton(
                "✅ Отметить выплаченным",
                callback_data=f"paid_{req_id}"
            ),
            InlineKeyboardButton(
                "❌ Отклонить",
                callback_data=f"reject_{req_id}"
            )
        ]]

        await bot_app.bot.send_message(
            ADMIN_ID,
            f"Новая заявка №{req_id}\n"
            f"Пользователь: {user_id}\n"
            "Сумма: 15 ⭐",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

        return

    # ОБРАБОТКА ЗАЯВОК АДМИНИСТРАТОРОМ
    if action.startswith(("paid_", "reject_")):

        if user_id != ADMIN_ID:
            await query.message.reply_text("Нет доступа.")
            return

        try:
            req_id = int(action.split("_")[1])
        except ValueError:
            return

        status = (
            "paid"
            if action.startswith("paid_")
            else "rejected"
        )

        async with db.acquire() as c:
            async with c.transaction():

                req = await c.fetchrow("""
                    SELECT *
                    FROM withdrawals
                    WHERE id = $1
                    AND status = 'pending'
                    FOR UPDATE
                """, req_id)

                if not req:
                    await query.message.reply_text(
                        "Заявка уже обработана."
                    )
                    return

                await c.execute("""
                    UPDATE withdrawals
                    SET status = $1
                    WHERE id = $2
                """, status, req_id)

                if status == "rejected":
                    await c.execute("""
                        UPDATE users
                        SET balance = balance + $1
                        WHERE user_id = $2
                    """, req["amount"], req["user_id"])

        if status == "paid":

            await bot_app.bot.send_message(
                req["user_id"],
                "Твоя заявка отмечена администратором "
                "как выплаченная."
            )

        else:

            await bot_app.bot.send_message(
                req["user_id"],
                "Заявка отклонена. "
                "Звёзды возвращены на баланс."
            )

        await query.message.reply_text(
            f"Заявка №{req_id}: {status}"
        )


# =========================
# АДМИН-ПАНЕЛЬ
# =========================

async def admin(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    keyboard = [
        [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="admin_users")],
        [InlineKeyboardButton("⭐ Начислить звёзды", callback_data="admin_add")],
        [InlineKeyboardButton("💸 Заявки на вывод", callback_data="admin_withdrawals")]
    ]

    await update.message.reply_text(
        "⭐ STAR REFERRAL — ADMIN\n\nВыбери действие:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

    if update.effective_user.id != ADMIN_ID:
        return

    await update.message.reply_text(
        "⭐ STAR REFERRAL — ADMIN\n\n"
        "Панель администратора открыта."
    )


async def addstars(update, context):

    if update.effective_user.id != ADMIN_ID:
        return

    if len(context.args) != 2:
        await update.message.reply_text(
            "Использование:\n"
            "/addstars ID СУММА\n\n"
            "Пример:\n"
            "/addstars 123456789 10"
        )
        return

    try:
        target_id = int(context.args[0])
        amount = int(context.args[1])
    except ValueError:
        await update.message.reply_text(
            "ID и сумма должны быть числами."
        )
        return

    if amount <= 0 or amount > 100000:
        await update.message.reply_text(
            "Сумма должна быть от 1 до 100000."
        )
        return

    async with db.acquire() as c:
        row = await c.fetchrow("""
            UPDATE users
            SET balance = balance + $1
            WHERE user_id = $2
            RETURNING balance
        """, amount, target_id)

    if not row:
        await update.message.reply_text(
            "Пользователь не найден."
        )
        return

    await update.message.reply_text(
        f"✅ Начислено {amount} ⭐\n"
        f"Пользователь: {target_id}\n"
        f"Новый баланс: {row['balance']} ⭐"
    )

    try:
        await bot_app.bot.send_message(
            target_id,
            f"⭐ Тебе начислено {amount} звёзд!"
        )
    except Exception:
        pass




# =========================
# ПРОВЕРКА TELEGRAM MINI APP
# =========================

def verify_telegram_data(init_data):

    if not init_data:
        return None

    values = dict(
        parse_qsl(
            init_data,
            keep_blank_values=True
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
        hashlib.sha256
    ).digest()

    calculated_hash = hmac.new(
        secret_key,
        data_check_string.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(
        calculated_hash,
        received_hash
    ):
        return None

    try:

        auth_date = int(values["auth_date"])

        if time.time() - auth_date > 86400:
            return None

        if auth_date > time.time() + 60:
            return None

        user = json.loads(values["user"])

        if user.get("is_bot") or not user.get("id"):
            return None

        return user

    except (ValueError, KeyError, TypeError):
        return None


# =========================
# MINI APP API
# =========================
async def api_withdraw(request):

    headers = {
        "Access-Control-Allow-Origin": FRONTEND_URL,
        "Access-Control-Allow-Headers":
            "Content-Type, X-Telegram-Init-Data",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Vary": "Origin"
    }

    if request.method == "OPTIONS":
        return web.Response(status=204, headers=headers)

    init_data = request.headers.get(
        "X-Telegram-Init-Data", ""
    )

    user = verify_telegram_data(init_data)

    if not user:
        return web.json_response(
            {"error": "Unauthorized"},
            status=401,
            headers=headers
        )

    user_id = int(user["id"])
    amount = 15

    async with db.acquire() as c:
        async with c.transaction():

            row = await c.fetchrow("""
                UPDATE users
                SET balance = balance - $1
                WHERE user_id = $2
                AND balance >= $1
                RETURNING balance
            """, amount, user_id)

            if not row:
                return web.json_response(
                    {"error": "Недостаточно звёзд"},
                    status=400,
                    headers=headers
                )

            req = await c.fetchrow("""
                INSERT INTO withdrawals (
                    user_id, amount, status
                )
                VALUES ($1, $2, 'pending')
                RETURNING id
            """, user_id, amount)

    req_id = req["id"]

    try:
        keyboard = [[
            InlineKeyboardButton(
                "✅ Выплачено",
                callback_data=f"paid_{req_id}"
            ),
            InlineKeyboardButton(
                "❌ Отклонить",
                callback_data=f"reject_{req_id}"
            )
        ]]

        await bot_app.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"💸 Новая заявка №{req_id}\n"
                f"Пользователь: {user_id}\n"
                f"Сумма: {amount} ⭐"
            ),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except Exception:
        pass

    return web.json_response(
        {
            "success": True,
            "request_id": req_id,
            "amount": amount,
            "balance": row["balance"]
        },
        headers=headers
    )
async def api_me(request):

    headers = {
        "Access-Control-Allow-Origin": FRONTEND_URL,
        "Access-Control-Allow-Headers":
            "Content-Type, X-Telegram-Init-Data",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Vary": "Origin"
    }

    # CORS PREFLIGHT
    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=headers
        )

    init_data = request.headers.get(
        "X-Telegram-Init-Data",
        ""
    )

    user = verify_telegram_data(init_data)

    if not user:
        return web.json_response(
            {"error": "Unauthorized"},
            status=401,
            headers=headers
        )

    user_id = int(user["id"])

    username = (
        user.get("username")
        or user.get("first_name")
        or "Пользователь"
    )

    async with db.acquire() as c:

        await c.execute("""
            INSERT INTO users (
                user_id,
                username
            )
            VALUES ($1, $2)
            ON CONFLICT (user_id)
            DO UPDATE SET username = EXCLUDED.username
        """, user_id, username)

        row = await c.fetchrow("""
            SELECT
                balance,
                (
                    SELECT COUNT(*)
                    FROM users
                    WHERE invited_by = $1
                    AND rewarded = TRUE
                ) AS friends
            FROM users
            WHERE user_id = $1
        """, user_id)

    if not row:
        return web.json_response(
            {"error": "User not found"},
            status=404,
            headers=headers
        )

    result = {
        "balance": row["balance"],
        "friends": row["friends"],
        "earned": row["friends"] * 3,
        "username": username
    }

    return web.json_response(
        result,
        headers=headers
    )


# =========================
# TELEGRAM WEBHOOK
# =========================

async def webhook(request):

    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        ""
    )

    if not hmac.compare_digest(
        secret,
        WEBHOOK_SECRET
    ):
        raise web.HTTPForbidden()

    try:

        data = await request.json()

        update = Update.de_json(
            data,
            bot_app.bot
        )

        await bot_app.update_queue.put(update)

    except Exception:

        log.exception("Webhook update error")

        raise web.HTTPBadRequest()

    return web.Response(text="OK")


# =========================
# ПРОВЕРКА РАБОТЫ СЕРВЕРА
# =========================

async def health(request):
    return web.Response(
        text="STAR REFERRAL OK"
    )


# =========================
# ЗАПУСК
# =========================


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
        CallbackQueryHandler(buttons)
    )

    await bot_app.initialize()
    await bot_app.start()


    app = web.Application()

    app.router.add_get("/", health)

    app.router.add_get("/api/me", api_me)
    app.router.add_options("/api/me", api_me)

    app.router.add_post("/api/withdraw", api_withdraw)
    app.router.add_options("/api/withdraw", api_withdraw)

    app.router.add_post(
        "/telegram-webhook",
        webhook
    )

    runner = web.AppRunner(app)

    await runner.setup()

    port = int(
        os.environ.get("PORT", "10000")
    )

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port
    )

    await site.start()

    await bot_app.bot.set_webhook(
        url=f"{PUBLIC_URL}/telegram-webhook",
        secret_token=WEBHOOK_SECRET
    )

    log.info("STAR REFERRAL started")

    try:

        await asyncio.Event().wait()

    finally:

        await bot_app.bot.delete_webhook()

        await runner.cleanup()

        await bot_app.stop()
        await bot_app.shutdown()

        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
