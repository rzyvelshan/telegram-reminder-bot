"""
Telegram Xatırlatma Botu (Azərbaycan dili, Bakı vaxtı).

Əmrlər:
  /start  - botu başlatmaq
  /help   - kömək
  /add    - yeni xatırlatma əlavə etmək
  /list   - xatırlatmaların siyahısı
  /edit   - xatırlatmanı dəyişmək
  /delete - xatırlatmanı silmək
  /cancel - cari əməliyyatı ləğv etmək

Bot tokeni BOT_TOKEN mühit dəyişənindən oxunur.
Verilənlər bazasının yeri DB_PATH mühit dəyişənindən oxunur.
"""

import logging
import os
import re
import sqlite3
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    Defaults,
    MessageHandler,
    filters,
)

# ----------------------------------------------------------------------
# Parametrlər
# ----------------------------------------------------------------------

TZ = ZoneInfo("Asia/Baku")
BOT_TOKEN = os.environ.get("BOT_TOKEN")
DB_PATH = os.environ.get("DB_PATH", "reminders.db")

WEEKDAYS = [
    "Bazar ertəsi",
    "Çərşənbə axşamı",
    "Çərşənbə",
    "Cümə axşamı",
    "Cümə",
    "Şənbə",
    "Bazar",
]

KIND_NAMES = {
    "once": "Bir dəfəlik",
    "daily": "Hər gün",
    "weekly": "Hər həftə",
}

# Söhbət mərhələləri
TEXT, KIND, WEEKDAY, WHEN = range(4)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

HELP_TEXT = (
    "📌 Əmrlər:\n\n"
    "/add — yeni xatırlatma əlavə etmək\n"
    "/list — bütün xatırlatmalarınızı görmək\n"
    "/edit — xatırlatmanı dəyişmək (məs.: /edit 3)\n"
    "/delete — xatırlatmanı silmək (məs.: /delete 3)\n"
    "/cancel — başladığınız əməliyyatı ləğv etmək\n"
    "/help — bu kömək mətni\n\n"
    "🕒 Xatırlatma növləri:\n"
    "• Bir dəfəlik — məs.: 25.12.2026 14:30 və ya sadəcə 14:30\n"
    "• Hər gün — məs.: 08:00\n"
    "• Hər həftə — həftənin günü + saat\n\n"
    "Bütün vaxtlar Bakı vaxtı ilədir."
)


# ----------------------------------------------------------------------
# Verilənlər bazası (SQLite)
# ----------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id     INTEGER NOT NULL,
                text        TEXT    NOT NULL,
                kind        TEXT    NOT NULL,
                run_at      TEXT,
                time_of_day TEXT,
                weekday     INTEGER,
                created_at  TEXT    NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def db_add(chat_id, text, kind, run_at, time_of_day, weekday) -> int:
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO reminders (chat_id, text, kind, run_at, time_of_day, weekday, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (chat_id, text, kind, run_at, time_of_day, weekday,
             datetime.now(TZ).isoformat()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def db_update(rid, text, kind, run_at, time_of_day, weekday) -> None:
    conn = _connect()
    try:
        conn.execute(
            "UPDATE reminders SET text = ?, kind = ?, run_at = ?, time_of_day = ?, weekday = ? "
            "WHERE id = ?",
            (text, kind, run_at, time_of_day, weekday, rid),
        )
        conn.commit()
    finally:
        conn.close()


def db_get(rid, chat_id=None):
    conn = _connect()
    try:
        if chat_id is None:
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM reminders WHERE id = ? AND chat_id = ?", (rid, chat_id)
            ).fetchone()
        return row
    finally:
        conn.close()


def db_list(chat_id):
    conn = _connect()
    try:
        return conn.execute(
            "SELECT * FROM reminders WHERE chat_id = ? ORDER BY id", (chat_id,)
        ).fetchall()
    finally:
        conn.close()


def db_all():
    conn = _connect()
    try:
        return conn.execute("SELECT * FROM reminders").fetchall()
    finally:
        conn.close()


def db_delete(rid) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM reminders WHERE id = ?", (rid,))
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Köməkçi funksiyalar
# ----------------------------------------------------------------------

def describe(row) -> str:
    """Xatırlatmanın vaxtını oxunaqlı şəkildə qaytarır."""
    kind = row["kind"]
    if kind == "once":
        dt = datetime.fromisoformat(row["run_at"]).astimezone(TZ)
        return f"{dt:%d.%m.%Y %H:%M} (bir dəfəlik)"
    if kind == "daily":
        return f"hər gün, saat {row['time_of_day']}"
    return f"hər həftə, {WEEKDAYS[row['weekday']]}, saat {row['time_of_day']}"


def parse_time(text: str):
    """'08:00' və ya '8.00' formatını oxuyur. Səhvdirsə None qaytarır."""
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", text)
    if not m:
        return None
    h, mnt = int(m.group(1)), int(m.group(2))
    if h > 23 or mnt > 59:
        return None
    return h, mnt


def parse_once(text: str):
    """
    Bir dəfəlik xatırlatma üçün tarix və saatı oxuyur.
    '25.12.2026 14:30' və ya sadəcə '14:30' (bu gün, keçibsə sabah).
    Səhvdirsə None qaytarır.
    """
    now = datetime.now(TZ)

    m = re.fullmatch(r"\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2})[:.](\d{2})\s*", text)
    if m:
        d, mo, y, h, mi = (int(x) for x in m.groups())
        try:
            return datetime(y, mo, d, h, mi, tzinfo=TZ)
        except ValueError:
            return None

    t = parse_time(text)
    if t:
        dt = now.replace(hour=t[0], minute=t[1], second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt

    return None


def job_name(rid) -> str:
    return f"reminder-{rid}"


def unschedule(job_queue, rid) -> None:
    for job in job_queue.get_jobs_by_name(job_name(rid)):
        job.schedule_removal()


def schedule(job_queue, row) -> None:
    """Xatırlatmanı JobQueue-ya əlavə edir (əvvəlki varsa, silir)."""
    rid = row["id"]
    unschedule(job_queue, rid)
    kind = row["kind"]

    if kind == "once":
        run_at = datetime.fromisoformat(row["run_at"])
        now = datetime.now(TZ)
        if run_at <= now:
            # Bot işləmədiyi vaxt keçib — dərhal göndər
            run_at = now + timedelta(seconds=5)
        job_queue.run_once(
            send_reminder, when=run_at, chat_id=row["chat_id"],
            name=job_name(rid), data=rid,
        )
        return

    h, mi = (int(x) for x in row["time_of_day"].split(":"))
    t = time(h, mi, tzinfo=TZ)

    if kind == "daily":
        job_queue.run_daily(
            send_reminder, time=t, chat_id=row["chat_id"],
            name=job_name(rid), data=rid,
        )
    elif kind == "weekly":
        # python-telegram-bot-da 0 = Bazar, 1 = Bazar ertəsi ... 6 = Şənbə
        # Bazada isə 0 = Bazar ertəsi ... 6 = Bazar saxlanılır
        ptb_day = (row["weekday"] + 1) % 7
        job_queue.run_daily(
            send_reminder, time=t, days=(ptb_day,), chat_id=row["chat_id"],
            name=job_name(rid), data=rid,
        )


async def send_reminder(context: ContextTypes.DEFAULT_TYPE) -> None:
    rid = context.job.data
    row = db_get(rid)
    if row is None:
        return
    try:
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text=f"⏰ Xatırlatma:\n\n{row['text']}",
        )
    except Exception as e:
        logger.warning("Xatırlatma #%s göndərilmədi: %s", rid, e)
    if row["kind"] == "once":
        db_delete(rid)


def kind_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("1️⃣ Bir dəfəlik", callback_data="kind:once")],
        [InlineKeyboardButton("🔁 Hər gün", callback_data="kind:daily")],
        [InlineKeyboardButton("📅 Hər həftə", callback_data="kind:weekly")],
    ])


def weekday_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(name, callback_data=f"wd:{i}")]
            for i, name in enumerate(WEEKDAYS)]
    return InlineKeyboardMarkup(rows)


def reminders_keyboard(rows, prefix: str) -> InlineKeyboardMarkup:
    buttons = []
    for r in rows:
        label = r["text"] if len(r["text"]) <= 30 else r["text"][:30] + "…"
        buttons.append([InlineKeyboardButton(f"#{r['id']} — {label}",
                                             callback_data=f"{prefix}:{r['id']}")])
    return InlineKeyboardMarkup(buttons)


# ----------------------------------------------------------------------
# Sadə əmrlər
# ----------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    name = update.effective_user.first_name or ""
    await update.message.reply_text(
        f"Salam, {name}! 👋\n"
        "Mən xatırlatma botuyam. Mənə nəyi və nə vaxt xatırlatmalı olduğumu deyin, "
        "vaxtı gələndə sizə yazacağam.\n\n" + HELP_TEXT
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = db_list(update.effective_chat.id)
    if not rows:
        await update.message.reply_text(
            "Hələ heç bir xatırlatmanız yoxdur. Əlavə etmək üçün /add yazın."
        )
        return
    lines = ["📋 Xatırlatmalarınız:\n"]
    for r in rows:
        lines.append(f"#{r['id']} — {r['text']}\n     🕒 {describe(r)}")
    lines.append("\nSilmək: /delete nömrə   •   Dəyişmək: /edit nömrə")
    await update.message.reply_text("\n".join(lines))


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if context.args:
        if not context.args[0].isdigit():
            await update.message.reply_text("Nömrəni rəqəmlə yazın, məsələn: /delete 3")
            return
        await do_delete(update.message.reply_text, context, chat_id, int(context.args[0]))
        return

    rows = db_list(chat_id)
    if not rows:
        await update.message.reply_text("Silinəcək xatırlatma yoxdur.")
        return
    await update.message.reply_text(
        "Hansı xatırlatmanı silmək istəyirsiniz?",
        reply_markup=reminders_keyboard(rows, "del"),
    )


async def delete_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    rid = int(query.data.split(":")[1])
    await do_delete(query.edit_message_text, context, update.effective_chat.id, rid)


async def do_delete(reply, context, chat_id: int, rid: int) -> None:
    row = db_get(rid, chat_id)
    if row is None:
        await reply(f"#{rid} nömrəli xatırlatma tapılmadı. Siyahı üçün /list yazın.")
        return
    unschedule(context.job_queue, rid)
    db_delete(rid)
    await reply(f"🗑 #{rid} nömrəli xatırlatma silindi:\n{row['text']}")


async def unknown_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Bu mesajı başa düşmədim. Yeni xatırlatma üçün /add, kömək üçün /help yazın."
    )


# ----------------------------------------------------------------------
# Əlavə etmə və dəyişmə (addım-addım söhbət)
# ----------------------------------------------------------------------

async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text(
        "✍️ Nəyi xatırlatmalıyam? Mətni yazın.\n(Ləğv etmək üçün /cancel)"
    )
    return TEXT


async def begin_edit(context, chat_id: int, rid: int) -> int:
    row = db_get(rid, chat_id)
    if row is None:
        await context.bot.send_message(
            chat_id, f"#{rid} nömrəli xatırlatma tapılmadı. Siyahı üçün /list yazın."
        )
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["edit_id"] = rid
    context.user_data["old_text"] = row["text"]
    await context.bot.send_message(
        chat_id,
        f"✏️ #{rid} dəyişdirilir.\n"
        f"Hazırkı mətn: {row['text']}\n"
        f"Hazırkı vaxt: {describe(row)}\n\n"
        "Yeni mətni yazın. Köhnə mətni saxlamaq üçün sadəcə - (tire) göndərin.\n"
        "(Ləğv etmək üçün /cancel)",
    )
    return TEXT


async def edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = update.effective_chat.id
    if context.args:
        if not context.args[0].isdigit():
            await update.message.reply_text("Nömrəni rəqəmlə yazın, məsələn: /edit 3")
            return ConversationHandler.END
        return await begin_edit(context, chat_id, int(context.args[0]))

    rows = db_list(chat_id)
    if not rows:
        await update.message.reply_text("Dəyişiləcək xatırlatma yoxdur.")
        return ConversationHandler.END
    await update.message.reply_text(
        "Hansı xatırlatmanı dəyişmək istəyirsiniz?",
        reply_markup=reminders_keyboard(rows, "edit"),
    )
    return ConversationHandler.END


async def edit_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)
    rid = int(query.data.split(":")[1])
    return await begin_edit(context, update.effective_chat.id, rid)


async def got_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if context.user_data.get("edit_id") and text == "-":
        text = context.user_data["old_text"]
    if not text:
        await update.message.reply_text("Mətn boş ola bilməz. Yenidən yazın.")
        return TEXT
    context.user_data["text"] = text
    await update.message.reply_text(
        "Xatırlatma necə olsun?", reply_markup=kind_keyboard()
    )
    return KIND


async def got_kind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    kind = query.data.split(":")[1]
    context.user_data["kind"] = kind
    await query.edit_message_text(f"Seçildi: {KIND_NAMES[kind]}")

    if kind == "weekly":
        await query.message.reply_text(
            "Həftənin hansı günü?", reply_markup=weekday_keyboard()
        )
        return WEEKDAY

    if kind == "once":
        await query.message.reply_text(
            "📆 Tarix və saatı yazın.\n"
            "Məsələn: 25.12.2026 14:30\n"
            "Və ya sadəcə saat: 14:30 (bu gün; keçibsə — sabah)"
        )
    else:
        await query.message.reply_text("🕒 Saatı yazın. Məsələn: 08:00")
    return WHEN


async def got_weekday(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    wd = int(query.data.split(":")[1])
    context.user_data["weekday"] = wd
    await query.edit_message_text(f"Seçildi: {WEEKDAYS[wd]}")
    await query.message.reply_text("🕒 Saatı yazın. Məsələn: 09:00")
    return WHEN


async def got_when(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    data = context.user_data
    kind = data["kind"]
    raw = update.message.text

    run_at = time_of_day = weekday = None

    if kind == "once":
        dt = parse_once(raw)
        if dt is None:
            await update.message.reply_text(
                "Tarixi başa düşmədim. Belə yazın: 25.12.2026 14:30 və ya 14:30"
            )
            return WHEN
        if dt <= datetime.now(TZ):
            await update.message.reply_text(
                "Bu vaxt artıq keçib. Gələcəkdə bir vaxt yazın."
            )
            return WHEN
        run_at = dt.isoformat()
    else:
        t = parse_time(raw)
        if t is None:
            await update.message.reply_text("Saatı başa düşmədim. Belə yazın: 08:00")
            return WHEN
        time_of_day = f"{t[0]:02d}:{t[1]:02d}"
        if kind == "weekly":
            weekday = data["weekday"]

    chat_id = update.effective_chat.id
    edit_id = data.get("edit_id")

    if edit_id:
        if db_get(edit_id, chat_id) is None:
            await update.message.reply_text("Bu xatırlatma artıq silinib.")
            data.clear()
            return ConversationHandler.END
        db_update(edit_id, data["text"], kind, run_at, time_of_day, weekday)
        rid = edit_id
        title = "✅ Xatırlatma dəyişdirildi!"
    else:
        rid = db_add(chat_id, data["text"], kind, run_at, time_of_day, weekday)
        title = "✅ Xatırlatma əlavə edildi!"

    row = db_get(rid)
    schedule(context.job_queue, row)
    data.clear()

    await update.message.reply_text(
        f"{title}\n\n#{rid} — {row['text']}\n🕒 {describe(row)}\n\n"
        "Bütün xatırlatmalar: /list"
    )
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("❌ Ləğv edildi.")
    return ConversationHandler.END


# ----------------------------------------------------------------------
# Başlatma
# ----------------------------------------------------------------------

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Xəta baş verdi:", exc_info=context.error)


async def post_init(app: Application) -> None:
    init_db()
    rows = db_all()
    for row in rows:
        schedule(app.job_queue, row)
    logger.info("Bazadan %d xatırlatma yükləndi.", len(rows))

    await app.bot.set_my_commands([
        BotCommand("add", "Yeni xatırlatma"),
        BotCommand("list", "Xatırlatmaların siyahısı"),
        BotCommand("edit", "Xatırlatmanı dəyişmək"),
        BotCommand("delete", "Xatırlatmanı silmək"),
        BotCommand("cancel", "Ləğv etmək"),
        BotCommand("help", "Kömək"),
    ])


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("XƏTA: BOT_TOKEN mühit dəyişəni təyin edilməyib.")

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .defaults(Defaults(tzinfo=TZ))
        .post_init(post_init)
        .build()
    )

    conversation = ConversationHandler(
        entry_points=[
            CommandHandler("add", add_start),
            CommandHandler("edit", edit_cmd),
            CallbackQueryHandler(edit_button, pattern=r"^edit:\d+$"),
        ],
        states={
            TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_text)],
            KIND: [CallbackQueryHandler(got_kind, pattern=r"^kind:(once|daily|weekly)$")],
            WEEKDAY: [CallbackQueryHandler(got_weekday, pattern=r"^wd:[0-6]$")],
            WHEN: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_when)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(conversation)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CallbackQueryHandler(delete_button, pattern=r"^del:\d+$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_text))
    app.add_error_handler(error_handler)

    logger.info("Bot işə düşdü.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
