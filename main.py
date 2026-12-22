
import os
import sqlite3
import random
import logging

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes
)

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
CHANNEL_URL = os.environ["CHANNEL_URL"]

DB = "referral.db"


def db():
    return sqlite3.connect(DB)


def init_db():
    with db() as c:
        c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            username TEXT,
            balance INTEGER DEFAULT 0,
            referrer INTEGER,
            active INTEGER DEFAULT 0,
            captcha_answer INTEGER,
            captcha_ok INTEGER DEFAULT 0
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS payouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            amount INTEGER,
            status TEXT DEFAULT 'pending'
        )
        """)


def keyboard(rows):
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    referrer = None

    if context.args:
        try:
            candidate = int(context.args[0])
            if candidate != user.id:
                referrer = candidate
        except ValueError:
            pass

    with db() as c:
        existing = c.execute(
            "SELECT id FROM users WHERE id=?", (user.id,)
        ).fetchone()

        if not existing:
            c.execute(
                "INSERT INTO users (id, username, referrer) VALUES (?, ?, ?)",
                (user.id, user.username, referrer)
            )

        a, b = random.randint(2, 9), random.randint(2, 9)
        answer = a + b
        c.execute(
            "UPDATE users SET captcha_answer=?, captcha_ok=0 WHERE id=?",
            (answer, user.id)
        )

    buttons = [
        InlineKeyboardButton(str(x), callback_data=f"captcha:{x}")
        for x in random.sample(
            list(set([answer, answer + 1, answer - 1, answer + 2])),
            4
        )
    ]

    await update.message.reply_text(
        f"⭐ STAR REFERRAL\n\n"
        f"Приглашай друзей и получай по 3 ⭐ "
        f"за каждого подтверждённого участника.\n\n"
        f"Реши пример для проверки:\n{a} + {b} = ?",
        reply_markup=keyboard([buttons[:2], buttons[2:]])
    )


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = q.from_user.id
    data = q.data

    if data.startswith("captcha:"):
        answer = int(data.split(":")[1])

        with db() as c:
            row = c.execute(
                "SELECT captcha_answer FROM users WHERE id=?",
                (user_id,)
            ).fetchone()

            if not row or answer != row[0]:
                await q.edit_message_text(
                    "❌ Неверный ответ. Напиши /start и попробуй снова."
                )
                return

            c.execute(
                "UPDATE users SET captcha_ok=1 WHERE id=?", (user_id,)
            )

        await q.edit_message_text(
            "✅ Проверка пройдена!\n\n"
            "Теперь подпишись на наш канал и нажми «Проверить подписку».",
            reply_markup=keyboard([
                [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                [InlineKeyboardButton("🔍 Проверить подписку", callback_data="verify")]
            ])
        )
        return

    if data == "verify":
        with db() as c:
            row = c.execute(
                "SELECT referrer, active, captcha_ok FROM users WHERE id=?",
                (user_id,)
            ).fetchone()

        if not row or not row[2]:
            await q.edit_message_text("Сначала пройди проверку через /start.")
            return

        try:
            member = await context.bot.get_chat_member(CHANNEL_ID, user_id)
            subscribed = member.status in ("member", "administrator", "creator")
        except Exception:
            logging.exception("Subscription check failed")
            await q.edit_message_text(
                "Не удалось проверить подписку. Попробуй позже."
            )
            return

        if not subscribed:
            await q.edit_message_text(
                "❌ Ты ещё не подписан на канал.",
                reply_markup=keyboard([
                    [InlineKeyboardButton("📢 Подписаться", url=CHANNEL_URL)],
                    [InlineKeyboardButton("🔍 Проверить снова", callback_data="verify")]
                ])
            )
            return

        if not row[1]:
            with db() as c:
                c.execute(
                    "UPDATE users SET active=1 WHERE id=?", (user_id,)
                )
                if row[0]:
                    c.execute(
                        "UPDATE users SET balance=balance+3 WHERE id=?",
                        (row[0],)
                    )

        await q.edit_message_text(
            "✅ Подписка подтверждена!\n\n"
            "Добро пожаловать в STAR REFERRAL ⭐\n"
            "Используй меню бота."
        )
        return

    if data.startswith("approve:") or data.startswith("reject:"):
        if user_id != ADMIN_ID:
            return

        action, payout_id = data.split(":")
        payout_id = int(payout_id)

        with db() as c:
            payout = c.execute(
                "SELECT user_id, amount, status FROM payouts WHERE id=?",
                (payout_id,)
            ).fetchone()

            if not payout or payout[2] != "pending":
                await q.edit_message_text("Заявка уже обработана.")
                return

            target, amount, _ = payout

            if action == "approve":
                c.execute(
                    "UPDATE payouts SET status='approved' WHERE id=?",
                    (payout_id,)
                )
                result = "Одобрена. Не забудь вручную отправить награду."
            else:
                c.execute(
                    "UPDATE payouts SET status='rejected' WHERE id=?",
                    (payout_id,)
                )
                c.execute(
                    "UPDATE users SET balance=balance+? WHERE id=?",
                    (amount, target)
                )
                result = "Отклонена. Баланс возвращён."

        await q.edit_message_text(
            f"Заявка #{payout_id}: {result}"
        )
        return


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    with db() as c:
        row = c.execute(
            "SELECT balance, active FROM users WHERE id=?", (uid,)
        ).fetchone()
        refs = c.execute(
            "SELECT COUNT(*) FROM users WHERE referrer=? AND active=1",
            (uid,)
        ).fetchone()[0]

    if not row or not row[1]:
        await update.message.reply_text("Сначала пройди регистрацию через /start.")
        return

    await update.message.reply_text(
        f"⭐ ТВОЙ ПРОФИЛЬ\n\n"
        f"Баланс: {row[0]} ⭐\n"
        f"Приглашено друзей: {refs}\n"
        f"Награда: 3 ⭐ за друга"
    )


async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start={uid}"

    await update.message.reply_text(
        f"🔗 Твоя ссылка:\n{link}\n\n"
        f"Приглашай друзей и получай по 3 ⭐!"
    )


async def withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    with db() as c:
        row = c.execute(
            "SELECT balance, active FROM users WHERE id=?", (uid,)
        ).fetchone()

        if not row or not row[1]:
            await update.message.reply_text("Сначала пройди /start.")
            return

        amount = row[0]

        if amount < 15:
            await update.message.reply_text(
                f"Минимальный вывод — 15 ⭐.\nТвой баланс: {amount} ⭐"
            )
            return

        c.execute(
            "UPDATE users SET balance=balance-? WHERE id=?",
            (amount, uid)
        )
        cur = c.execute(
            "INSERT INTO payouts (user_id, amount) VALUES (?, ?)",
            (uid, amount)
        )
        payout_id = cur.lastrowid

    await update.message.reply_text(
        f"✅ Заявка #{payout_id} создана.\n"
        f"Сумма: {amount} ⭐\nОжидай ручной проверки."
    )

    await context.bot.send_message(
        ADMIN_ID,
        f"💸 НОВАЯ ЗАЯВКА #{payout_id}\n"
        f"Пользователь: {uid}\nСумма: {amount} ⭐",
        reply_markup=keyboard([[
            InlineKeyboardButton("✅ Одобрить", callback_data=f"approve:{payout_id}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"reject:{payout_id}")
        ]])
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⭐ STAR REFERRAL\n\n"
        "/start — регистрация\n"
        "/profile — баланс и статистика\n"
        "/invite — реферальная ссылка\n"
        "/withdraw — заявка на вывод\n"
        "/help — помощь"
    )


def main():
    init_db()
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("profile", profile))
    app.add_handler(CommandHandler("invite", invite))
    app.add_handler(CommandHandler("withdraw", withdraw))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(callback))

    app.run_polling()


if __name__ == "__main__":
    main()
