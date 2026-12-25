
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
                UPDATE users
                SET rewarded = TRUE,
                    subscribed = TRUE
                WHERE user_id = $1
            """, user_id)

            return bool(inserted)

# =========================
# START COMMAND
# =========================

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


# =========================
# WITHDRAWAL CREATION
# =========================

async def create_withdrawal(user_id):
    async with db.acquire() as conn:
        async with conn.transaction():

            row = await conn.fetchrow("""
                UPDATE users
                SET balance = balance - $1
                WHERE user_id = $2
                  AND balance >= $1
                RETURNING balance
            """, MIN_WITHDRAW, user_id)

            if not row:
                return None

            request_id = await conn.fetchval("""
                INSERT INTO withdrawals(user_id, amount, status)
                VALUES($1, $2, 'pending')
                RETURNING id
            """, user_id, MIN_WITHDRAW)

            return request_id


async def notify_admin(request_id, user_id, amount):
    keyboard = [[
        InlineKeyboardButton(
            "✅ Выплачено",
            callback_data=f"paid_{request_id}"
        ),
        InlineKeyboardButton(
            "❌ Отклонить",
            callback_data=f"reject_{request_id}"
        )
    ]]

    try:
        await bot_app.bot.send_message(
            ADMIN_ID,
            (
                f"📥 Новая заявка №{request_id}\n\n"
                f"Пользователь: {user_id}\n"
                f"Сумма: {amount} ⭐"
            ),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except TelegramError:
        log.exception("Admin notification failed")


# =========================
# BOT BUTTONS
# =========================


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

    # РЕФЕРАЛЬНАЯ ССЫЛКА
    if action == "invite":
        username = (await bot_app.bot.get_me()).username
        link = f"https://t.me/{username}?start=ref_{user_id}"

        await query.message.reply_text(
            "👥 Твоя реферальная ссылка:\n\n"
            f"{link}\n\n"
            f"За каждого подтверждённого друга — {REWARD} ⭐."
        )
        return

    # ПРОСМОТР ЗАЯВОК
    if action == "admin_withdrawals":
        if user_id != ADMIN_ID:
            return

        async with db.acquire() as conn:
            requests = await conn.fetch("""
                SELECT id, user_id, amount, created_at
                FROM withdrawals
                WHERE status = 'pending'
                ORDER BY created_at ASC
                LIMIT 30
            """)

        if not requests:
            await query.message.reply_text(
                "📭 Ожидающих заявок нет."
            )
            return

        await query.message.reply_text(
            f"💸 ОЖИДАЮЩИЕ ЗАЯВКИ: {len(requests)}"
        )

        for request in requests:
            request_id = request["id"]
            target_id = request["user_id"]
            amount = request["amount"]

            keyboard = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "✅ Выплачено",
                        callback_data=f"paid_{request_id}"
                    ),
                    InlineKeyboardButton(
                        "❌ Отклонить",
                        callback_data=f"reject_{request_id}"
                    )
                ]
            ])

            await query.message.reply_text(
                f"📥 Заявка №{request_id}\n"
                f"👤 ID: {target_id}\n"
                f"💰 Сумма: {amount} ⭐",
                reply_markup=keyboard
            )
        return

    # СОЗДАНИЕ ЗАЯВКИ
    if action == "withdraw":
        request_id = await create_withdrawal(user_id)

        if not request_id:
            await query.message.reply_text(
                f"Недостаточно звёзд.\n"
                f"Минимальный вывод — {MIN_WITHDRAW} ⭐."
            )
            return

        await query.message.reply_text(
            f"✅ Заявка №{request_id} принята.\n"
            f"Сумма: {MIN_WITHDRAW} ⭐\n"
            "Ожидай проверки администратором."
        )

        await notify_admin(
            request_id,
            user_id,
            MIN_WITHDRAW
        )
        return

    # ОБРАБОТКА ЗАЯВКИ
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

        try:
            if status == "paid":
                await bot_app.bot.send_message(
                    request["user_id"],
                    f"✅ Заявка №{request_id} отмечена как выплаченная."
                )
            else:
                await bot_app.bot.send_message(
                    request["user_id"],
                    f"❌ Заявка №{request_id} отклонена. "
                    "Звёзды возвращены на баланс."
                )
        except TelegramError:
            log.exception("User notification failed")

        await query.message.reply_text(
            f"✅ Заявка №{request_id}: {status}"
        )
        return


# =========================
# ADMIN COMMANDS
# =========================


async def admin(update, context):
    if update.effective_user.id != ADMIN_ID:
        return

    async with db.acquire() as conn:
        users = await conn.fetchval(
            "SELECT COUNT(*) FROM users"
        )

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
            FROM users
            WHERE rewarded = TRUE
              AND invited_by IS NOT NULL
        """)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "💸 Заявки на вывод",
                callback_data="admin_withdrawals"
            )
        ]
    ])

    await update.message.reply_text(
        "⭐ STAR REFERRAL — ADMIN\n\n"
        f"👤 Пользователей: {users}\n"
        f"👥 Подтверждённых рефералов: {referrals}\n"
        f"📥 Заявок ожидают: {pending}\n"
        f"💰 Общий баланс: {balance} ⭐",
        reply_markup=keyboard
    )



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
        result = await conn.execute("""
            UPDATE users
            SET balance = balance + $1
            WHERE user_id = $2
        """, amount, target_id)

    if result == "UPDATE 0":
        await update.message.reply_text(
            "Пользователь не найден."
        )
        return

    await update.message.reply_text(
        f"✅ Начислено {amount} ⭐ пользователю {target_id}."
    )

    try:
        await bot_app.bot.send_message(
            target_id,
            f"🎁 Администратор начислил тебе {amount} ⭐."
        )
    except TelegramError:
        log.warning("Could not notify user %s", target_id)


# =========================
# TELEGRAM MINI APP AUTH
# =========================

def verify_telegram_data(init_data):
    if not init_data:
        return None

    try:
        values = dict(
            parse_qsl(init_data, keep_blank_values=True)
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


# =========================
# CORS
# =========================

def cors_headers():
    return {
        "Access-Control-Allow-Origin": FRONTEND_URL,
        "Access-Control-Allow-Headers": "Content-Type, X-Telegram-Init-Data",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Content-Type": "application/json"
    }


# =========================
# MINI APP ACCOUNT API
# =========================

async def api_me(request):
    headers = cors_headers()

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=headers
        )

    user = verify_telegram_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )

    if not user:
        return web.json_response(
            {"error": "Unauthorized"},
            status=401,
            headers=headers
        )

    user_id = int(user["id"])

    await register_user(
        type("TelegramUser", (), {
            "id": user_id,
            "username": user.get("username"),
            "is_bot": False
        })()
    )

    async with db.acquire() as conn:
        row = await conn.fetchrow("""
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
        "earned": row["friends"] * REWARD,
        "username": user.get("username") or user.get("first_name")
    }

    return web.json_response(
        result,
        headers=headers
    )


# =========================
# MINI APP WITHDRAW API
# =========================

async def api_withdraw(request):
    headers = cors_headers()

    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers=headers
        )

    user = verify_telegram_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )

    if not user:
        return web.json_response(
            {"error": "Unauthorized"},
            status=401,
            headers=headers
        )

    user_id = int(user["id"])

    request_id = await create_withdrawal(user_id)

    if not request_id:
        return web.json_response(
            {
                "success": False,
                "error": f"Минимальный вывод — {MIN_WITHDRAW} ⭐"
            },
            status=400,
            headers=headers
        )

    await notify_admin(
        request_id,
        user_id,
        MIN_WITHDRAW
    )

    return web.json_response(
        {
            "success": True,
            "request_id": request_id,
            "amount": MIN_WITHDRAW,
            "message": "Заявка принята"
        },
        headers=headers
    )


# =========================
# TELEGRAM WEBHOOK
# =========================

async def webhook(request):
    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    )

    if secret != WEBHOOK_SECRET:
        raise web.HTTPForbidden()

    try:
        data = await request.json()
        update = Update.de_json(data, bot_app.bot)

        await bot_app.update_queue.put(update)

    except Exception:
        log.exception("Webhook update error")
        raise web.HTTPBadRequest()

    return web.Response(text="OK")


# =========================
# HEALTH CHECK
# =========================

async def health(request):
    return web.Response(text="STAR REFERRAL OK")


# =========================
# START SERVER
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
    app.router.add_route(
        "*", "/api/me", api_me
    )
    app.router.add_route(
        "*", "/api/withdraw", api_withdraw
    )
    app.router.add_post(
        "/telegram-webhook", webhook
    )

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.environ.get("PORT", "10000"))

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

    log.info("STAR REFERRAL 2.0 started")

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
