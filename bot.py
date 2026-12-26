import asyncio
import os
import random
import secrets
import sqlite3
import time
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramAPIError

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "data/bot.sqlite3")
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

bot = Bot(TOKEN)
dp = Dispatcher()
waiting = {}       # user_id -> {kind, target/message_id}
editing = set()
welcome_editing = set()
poll_setup = {}

ALIASES = ["روباه آبی 🦊", "گربه ماهی 🐱", "پاندای خندان 🐼", "جغد بنفش 🦉",
           "خرس قطبی 🐻‍❄️", "فلامینگوی صورتی 🦩", "لاک‌پشت سبز 🐢", "کوالای خوابالو 🐨"]
DAILY = [
    "اولین برداشتی که از من داشتی چی بود؟",
    "یه چیزی که همیشه می‌خواستی بهم بگی چیه؟",
    "به نظرت بهترین ویژگی من چیه؟",
    "اگه می‌تونستی یه سؤال ازم بپرسی چی بود؟",
    "یه اعتراف کوچیک و بامزه بکن 😄",
]

def connect():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con

def init_db():
    with connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
          topic TEXT NOT NULL DEFAULT 'ازم سؤال بپرس',
          welcome TEXT NOT NULL DEFAULT 'سلام! پیام ناشناست رو اینجا برام بفرست 💌',
          views INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0,
          received INTEGER NOT NULL DEFAULT 0, points INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS messages(
          id INTEGER PRIMARY KEY AUTOINCREMENT, sender INTEGER NOT NULL, recipient INTEGER NOT NULL,
          alias TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', created REAL NOT NULL,
          dest_message INTEGER, body TEXT);
        CREATE TABLE IF NOT EXISTS blocks(owner INTEGER NOT NULL, blocked INTEGER NOT NULL,
          PRIMARY KEY(owner,blocked));
        CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT,
          message_id INTEGER NOT NULL, reporter INTEGER NOT NULL, created REAL NOT NULL,
          status TEXT NOT NULL DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          emoji TEXT NOT NULL, PRIMARY KEY(message_id,user_id));
        CREATE TABLE IF NOT EXISTS alias_threads(
          sender INTEGER NOT NULL, recipient INTEGER NOT NULL, alias TEXT NOT NULL,
          PRIMARY KEY(sender,recipient));
        """)

def ensure_user(uid):
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if row is None:
            code = secrets.token_urlsafe(7).replace("-", "").replace("_", "")[:10]
            c.execute("INSERT OR IGNORE INTO users(id,code) VALUES(?,?)", (uid, code))
            row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return row

def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])

def main_keyboard():
    return keyboard([
        [("🔗 لینک من و QR", "my_link"), ("📊 آمار من", "stats")],
        [("🎨 موضوع لینک", "topic"), ("🔄 تغییر لینک", "change_link")],
        [("🔔 روشن/خاموش کردن دریافت", "toggle"), ("✏️ متن خوش‌آمد", "welcome")],
        [("💡 سؤال روز", "daily")],
    ])

def admin_keyboard():
    # مدیر امکانات عادی خودش را دارد و ابزارهای مدیریتی جداگانه هم می‌بیند.
    return keyboard([
        [("🔗 لینک من و QR", "my_link"), ("📊 آمار من", "stats")],
        [("🎨 موضوع لینک", "topic"), ("🔄 تغییر لینک", "change_link")],
        [("🔔 روشن/خاموش کردن دریافت", "toggle"), ("✏️ متن خوش‌آمد", "welcome")],
        [("💡 سؤال روز", "daily"), ("🗳 ساخت نظرسنجی", "poll_help")],
        [("🛠 پنل مدیریت", "admin_panel"), ("🚩 گزارش‌ها", "admin_reports")],
        [("📢 راهنمای پیام همگانی", "admin_broadcast")],
    ])

def home_keyboard(uid):
    return admin_keyboard() if uid == ADMIN_ID else main_keyboard()

async def link_for(uid):
    u = ensure_user(uid)
    me = await bot.get_me()
    return f"https://t.me/{me.username}?start={u['code']}"

async def send_home(message):
    await message.answer(
        "سلام! به پیام‌ناشناس خوش اومدی 💌\n"
        "لینک اختصاصی‌ات رو بساز و هرجا خواستی به اشتراک بذار.",
        reply_markup=home_keyboard(message.from_user.id)
    )

async def deliver_copy(message: Message, recipient: int, controls=None):
    return await bot.copy_message(
        chat_id=recipient, from_chat_id=message.chat.id,
        message_id=message.message_id, reply_markup=controls
    )

def message_controls(mid):
    return keyboard([
        [("↩️ پاسخ ناشناس", f"reply:{mid}"), ("👀 پیام دیده شد", f"seen:{mid}")],
        [("❤️", f"react:{mid}:❤️"), ("😂", f"react:{mid}:😂"),
         ("😮", f"react:{mid}:😮"), ("👎", f"react:{mid}:👎")],
        [("🚫 بلاک فرستنده", f"block:{mid}"), ("🚩 گزارش", f"report:{mid}")],
    ])

async def send_anonymous(message: Message, sender: int, recipient: int, alias=None):
    if sender == recipient:
        await message.answer("نمی‌تونی برای خودت پیام ناشناس بفرستی 😄")
        return
    target = ensure_user(recipient)
    if not target["enabled"]:
        await message.answer("صاحب این لینک فعلاً دریافت پیام رو خاموش کرده 🔕")
        return
    with connect() as c:
        if c.execute("SELECT 1 FROM blocks WHERE owner=? AND blocked=?", (recipient, sender)).fetchone():
            await message.answer("امکان ارسال پیام به این کاربر وجود نداره.")
            return
        if alias is None:
            thread = c.execute("SELECT alias FROM alias_threads WHERE sender=? AND recipient=?",
                               (sender, recipient)).fetchone()
            if thread:
                alias = thread["alias"]
            else:
                alias = random.choice(ALIASES)
                c.execute("INSERT OR IGNORE INTO alias_threads(sender,recipient,alias) VALUES(?,?,?)",
                          (sender, recipient, alias))
        cur = c.execute(
            "INSERT INTO messages(sender,recipient,alias,created,body) VALUES(?,?,?,?,?)",
            (sender, recipient, alias, time.time(), (message.text or message.caption or "پیام چندرسانه‌ای")[:500])
        )
        mid = cur.lastrowid
    try:
        sent = await deliver_copy(message, recipient, message_controls(mid))
    except TelegramAPIError:
        with connect() as c:
            c.execute("DELETE FROM messages WHERE id=?", (mid,))
        await message.answer("ارسال انجام نشد. شاید کاربر ربات رو شروع نکرده یا دریافت پیام رو بسته.")
        return
    with connect() as c:
        c.execute("UPDATE messages SET dest_message=? WHERE id=?", (sent.message_id, mid))
        c.execute("UPDATE users SET sent=sent+1, points=points+1 WHERE id=?", (sender,))
        c.execute("UPDATE users SET received=received+1 WHERE id=?", (recipient,))
    await message.answer(
        f"پیامت ناشناس فرستاده شد 💌\nنام مستعار تو در این گفتگو: {alias}",
        reply_markup=keyboard([[("✏️ ویرایش تا قبل از دیده‌شدن", f"edit:{mid}"),
                                ("🗑 حذف تا قبل از دیده‌شدن", f"delete:{mid}")]])
    )

@dp.message(CommandStart())
async def start(message: Message):
    ensure_user(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        code = parts[1].strip()
        with connect() as c:
            target = c.execute("SELECT * FROM users WHERE code=?", (code,)).fetchone()
            if target:
                c.execute("UPDATE users SET views=views+1 WHERE id=?", (target["id"],))
        if not target:
            await send_home(message)
            return
        if target["id"] == message.from_user.id:
            await message.answer("این لینک خودته 😄", reply_markup=home_keyboard(message.from_user.id))
            return
        if not target["enabled"]:
            await message.answer("صاحب این لینک فعلاً دریافت پیام رو خاموش کرده 🔕")
            return
        waiting[message.from_user.id] = {"kind": "new", "recipient": target["id"]}
        await message.answer(
            f"{target['welcome']}\n\nموضوع: {target['topic']}\n"
            "حالا متن، عکس، ویدیو، ویس، گیف، استیکر یا فایل رو بفرست 💌\n"
            "برای لغو /cancel رو بزن."
        )
        return
    await send_home(message)

@dp.message(Command("cancel"))
async def cancel(message: Message):
    waiting.pop(message.from_user.id, None)
    editing.discard(message.from_user.id)
    welcome_editing.discard(message.from_user.id)
    poll_setup.pop(message.from_user.id, None)
    await message.answer("لغو شد.", reply_markup=home_keyboard(message.from_user.id))

@dp.callback_query(F.data == "my_link")
async def my_link(q: CallbackQuery):
    await q.message.answer(f"🔗 لینک اختصاصی تو:\n{await link_for(q.from_user.id)}\n\n"
                            "برای ساخت QR، همین لینک رو در یک QR ساز وارد کن.")
    await q.answer()

@dp.callback_query(F.data == "stats")
async def stats(q: CallbackQuery):
    u = ensure_user(q.from_user.id)
    await q.message.answer(
        f"📊 آمار تو\n\n👁 بازدید لینک: {u['views']}\n"
        f"📨 پیام‌های ارسالی: {u['sent']}\n💌 پیام‌های دریافتی: {u['received']}\n"
        f"⭐ امتیاز: {u['points']}\n🏅 نشان: {'💎 فعال' if u['points'] >= 20 else '🌱 تازه‌کار'}"
    )
    await q.answer()

@dp.callback_query(F.data == "topic")
async def topic(q: CallbackQuery):
    await q.message.answer("موضوع لینک رو انتخاب کن:", reply_markup=keyboard([
        [("❓ ازم سؤال بپرس", "settopic:ازم سؤال بپرس")],
        [("💭 نظرت درباره‌م", "settopic:نظرت درباره‌م")],
        [("🤫 اعتراف کن", "settopic:اعتراف کن")],
    ]))
    await q.answer()

@dp.callback_query(F.data.startswith("settopic:"))
async def set_topic(q: CallbackQuery):
    value = q.data.split(":", 1)[1]
    with connect() as c:
        c.execute("UPDATE users SET topic=? WHERE id=?", (value, q.from_user.id))
    await q.answer("موضوع تغییر کرد ✅")
    await q.message.answer("موضوع جدید: " + value)

@dp.callback_query(F.data == "toggle")
async def toggle(q: CallbackQuery):
    with connect() as c:
        row = c.execute("SELECT enabled FROM users WHERE id=?", (q.from_user.id,)).fetchone()
        enabled = 0 if row["enabled"] else 1
        c.execute("UPDATE users SET enabled=? WHERE id=?", (enabled, q.from_user.id))
    await q.answer("دریافت پیام روشن شد 🔔" if enabled else "دریافت پیام خاموش شد 🔕", show_alert=True)

@dp.callback_query(F.data == "change_link")
async def change_link(q: CallbackQuery):
    code = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:11]
    with connect() as c:
        c.execute("UPDATE users SET code=? WHERE id=?", (code, q.from_user.id))
    await q.message.answer("لینک قبلی باطل شد. لینک جدیدت:\n" + await link_for(q.from_user.id))
    await q.answer("لینک جدید ساخته شد ✅")

@dp.callback_query(F.data == "welcome")
async def welcome(q: CallbackQuery):
    welcome_editing.add(q.from_user.id)
    await q.message.answer("متن خوش‌آمد جدیدت رو بفرست. برای لغو /cancel")
    await q.answer()

@dp.callback_query(F.data == "daily")
async def daily(q: CallbackQuery):
    await q.message.answer("💡 سؤال امروز:\n" + random.choice(DAILY) +
                            "\n\nلینکت رو با دوستات به اشتراک بذار!")
    await q.answer()

@dp.callback_query(F.data == "poll_help")
async def poll_help(q: CallbackQuery):
    if q.from_user.id != ADMIN_ID:
        await q.answer("⛔️ فقط مدیر می‌تونه نظرسنجی بسازه.", show_alert=True)
        return
    poll_setup[q.from_user.id] = "question"
    await q.message.answer("🗳 سؤال نظرسنجی رو بفرست. بعدش گزینه‌ها رو در یک پیام جدا با ویرگول جدا کن.\nلغو: /cancel")
    await q.answer()

@dp.callback_query(F.data.startswith("reply:"))
async def reply(q: CallbackQuery):
    mid = int(q.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT * FROM messages WHERE id=? AND recipient=?", (mid, q.from_user.id)).fetchone()
    if not row:
        await q.answer("پیام پیدا نشد.", show_alert=True)
        return
    waiting[q.from_user.id] = {"kind": "reply", "recipient": row["sender"], "alias": row["alias"]}
    await q.message.answer("پاسخت رو بفرست؛ هویتت برای طرف مقابل نمایش داده نمی‌شه. لغو: /cancel")
    await q.answer()

@dp.callback_query(F.data.startswith("seen:"))
async def seen(q: CallbackQuery):
    mid = int(q.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT * FROM messages WHERE id=? AND recipient=?", (mid, q.from_user.id)).fetchone()
        first_view = bool(row and row["state"] == "pending")
        if first_view:
            c.execute("UPDATE messages SET state='seen' WHERE id=?", (mid,))
    if first_view:
        try:
            await bot.send_message(row["sender"], "👀 پیامت دیده شد!")
        except TelegramAPIError:
            pass
    await q.answer("ثبت شد 👀")

@dp.callback_query(F.data.startswith("edit:"))
async def edit(q: CallbackQuery):
    mid = int(q.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT * FROM messages WHERE id=? AND sender=?", (mid, q.from_user.id)).fetchone()
    if not row or row["state"] != "pending":
        await q.answer("این پیام دیگه قابل ویرایش نیست.", show_alert=True)
        return
    waiting[q.from_user.id] = {"kind": "edit", "mid": mid}
    await q.message.answer("نسخه جدید پیام رو بفرست. لغو: /cancel")
    await q.answer()

@dp.callback_query(F.data.startswith("delete:"))
async def delete(q: CallbackQuery):
    mid = int(q.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT * FROM messages WHERE id=? AND sender=? AND state='pending'", (mid, q.from_user.id)).fetchone()
        if row:
            c.execute("UPDATE messages SET state='deleted' WHERE id=?", (mid,))
    if row and row["dest_message"]:
        try:
            await bot.delete_message(row["recipient"], row["dest_message"])
        except TelegramAPIError:
            pass
    await q.answer("پیام حذف شد 🗑" if row else "پیام قابل حذف نیست.", show_alert=True)

@dp.callback_query(F.data.startswith("block:"))
async def block(q: CallbackQuery):
    mid = int(q.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT sender FROM messages WHERE id=? AND recipient=?", (mid, q.from_user.id)).fetchone()
        if row:
            c.execute("INSERT OR IGNORE INTO blocks(owner,blocked) VALUES(?,?)", (q.from_user.id, row["sender"]))
    await q.answer("فرستنده بلاک شد 🚫" if row else "پیام پیدا نشد.", show_alert=True)

@dp.callback_query(F.data.startswith("report:"))
async def report(q: CallbackQuery):
    mid = int(q.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT * FROM messages WHERE id=? AND recipient=?", (mid, q.from_user.id)).fetchone()
        if row:
            c.execute("INSERT INTO reports(message_id,reporter,created) VALUES(?,?,?)",
                      (mid, q.from_user.id, time.time()))
    if row and ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, f"🚩 گزارش جدید\nشناسه پیام: {mid}\nگزارش‌دهنده: {q.from_user.id}")
        except TelegramAPIError:
            pass
    await q.answer("گزارش ثبت شد 🚩" if row else "پیام پیدا نشد.", show_alert=True)

@dp.callback_query(F.data.startswith("react:"))
async def react(q: CallbackQuery):
    _, mid, emoji = q.data.split(":", 2)
    with connect() as c:
        row = c.execute("SELECT recipient FROM messages WHERE id=?", (int(mid),)).fetchone()
        if row and row["recipient"] == q.from_user.id:
            c.execute("INSERT OR REPLACE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)",
                      (int(mid), q.from_user.id, emoji))
    await q.answer("واکنش ثبت شد " + emoji if row else "پیام پیدا نشد.")

@dp.message(Command("admin"))
async def admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    with connect() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        msgs = c.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"]
        reports = c.execute("SELECT COUNT(*) n FROM reports WHERE status='open'").fetchone()["n"]
    await message.answer(f"🛠 پنل مدیر\n👥 کاربران: {users}\n💌 پیام‌ها: {msgs}\n🚩 گزارش‌های باز: {reports}\n"
                         "برای ارسال همگانی از /broadcast متن استفاده کن.", reply_markup=admin_keyboard())

@dp.callback_query(F.data == "admin_panel")
async def admin_panel_button(q: CallbackQuery):
    if q.from_user.id != ADMIN_ID:
        await q.answer("⛔️ دسترسی مدیر ندارید.", show_alert=True)
        return
    with connect() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        msgs = c.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"]
        reports = c.execute("SELECT COUNT(*) n FROM reports WHERE status='open'").fetchone()["n"]
    await q.message.answer(f"🛠 پنل مدیریت\n👥 کاربران: {users}\n💌 پیام‌ها: {msgs}\n🚩 گزارش‌های باز: {reports}\n"
                           "برای پیام همگانی: /broadcast متن", reply_markup=admin_keyboard())
    await q.answer()

@dp.callback_query(F.data == "admin_reports")
async def admin_reports(q: CallbackQuery):
    if q.from_user.id != ADMIN_ID:
        await q.answer("⛔️ دسترسی مدیر ندارید.", show_alert=True)
        return
    with connect() as c:
        rows = c.execute("SELECT id, message_id, reporter FROM reports WHERE status='open' ORDER BY created DESC LIMIT 15").fetchall()
    if not rows:
        await q.message.answer("✅ گزارشی برای بررسی وجود نداره.")
    else:
        for row in rows:
            await q.message.answer(
                f"🚩 گزارش #{row['id']}\nشناسه پیام: {row['message_id']}\nگزارش‌دهنده: {row['reporter']}",
                reply_markup=keyboard([[("✅ بستن گزارش", f"reportclose:{row['id']}")]])
            )
    await q.answer()

@dp.callback_query(F.data.startswith("reportclose:"))
async def close_report(q: CallbackQuery):
    if q.from_user.id != ADMIN_ID:
        await q.answer("⛔️ دسترسی مدیر ندارید.", show_alert=True)
        return
    rid = int(q.data.split(":")[1])
    with connect() as c:
        cur = c.execute("UPDATE reports SET status='closed' WHERE id=? AND status='open'", (rid,))
    await q.answer("گزارش بسته شد ✅" if cur.rowcount else "گزارش پیدا نشد یا قبلاً بسته شده.", show_alert=True)
    if cur.rowcount:
        await q.message.edit_reply_markup(reply_markup=None)

@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_help(q: CallbackQuery):
    if q.from_user.id != ADMIN_ID:
        await q.answer("⛔️ دسترسی مدیر ندارید.", show_alert=True)
        return
    await q.message.answer("برای ارسال پیام همگانی این دستور رو بفرست:\n/broadcast متن پیام")
    await q.answer()

@dp.message(Command("broadcast"))
async def broadcast(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    body = message.text.partition(" ")[2].strip()
    if not body:
        await message.answer("استفاده: /broadcast متن")
        return
    with connect() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM users").fetchall()]
    success = 0
    for uid in ids:
        try:
            await bot.send_message(uid, body)
            success += 1
        except TelegramAPIError:
            pass
    await message.answer(f"پیام همگانی به {success} کاربر ارسال شد.")

@dp.message(F.poll)
async def poll_answer(message: Message):
    await message.answer("این پیام نظرسنجی دریافت شد.")

@dp.message()
async def handle_message(message: Message):
    uid = message.from_user.id
    if uid in welcome_editing:
        welcome_editing.discard(uid)
        text = (message.text or "").strip()
        if not text:
            await message.answer("متن خوش‌آمد باید متنی باشه.")
            return
        with connect() as c:
            c.execute("UPDATE users SET welcome=? WHERE id=?", (text[:500], uid))
        await message.answer("متن خوش‌آمد ذخیره شد ✨", reply_markup=home_keyboard(uid))
        return
    if uid in poll_setup:
        if uid != ADMIN_ID:
            poll_setup.pop(uid, None)
            await message.answer("⛔️ ساخت نظرسنجی فقط برای مدیر فعاله.")
            return
        stage = poll_setup[uid]
        if stage == "question":
            poll_setup[uid] = {"question": (message.text or "نظرسنجی")[:250]}
            await message.answer("حالا گزینه‌ها رو با ویرگول جدا کن (حداقل ۲ و حداکثر ۱۰ گزینه).")
            return
        if isinstance(stage, dict):
            options = [x.strip() for x in (message.text or "").split(",") if x.strip()]
            poll_setup.pop(uid, None)
            if not 2 <= len(options) <= 10:
                await message.answer("باید بین ۲ تا ۱۰ گزینه وارد کنی.")
                return
            with connect() as c:
                ids = [r["id"] for r in c.execute("SELECT id FROM users WHERE enabled=1").fetchall()]
            sent_count = 0
            for target_id in ids:
                try:
                    await bot.send_poll(target_id, stage["question"], options, is_anonymous=True)
                    sent_count += 1
                    await asyncio.sleep(0.04)
                except TelegramAPIError:
                    continue
            await message.answer(f"✅ نظرسنجی ناشناس برای {sent_count} کاربر ارسال شد.")
            return
    task = waiting.pop(uid, None)
    if not task:
        await message.answer("برای شروع از دکمه‌های منو استفاده کن یا لینک ناشناس کسی رو باز کن. 💌",
                             reply_markup=home_keyboard(uid))
        return
    if task["kind"] in ("new", "reply"):
        await send_anonymous(message, uid, task["recipient"], task.get("alias"))
        return
    if task["kind"] == "edit":
        mid = task["mid"]
        with connect() as c:
            row = c.execute("SELECT * FROM messages WHERE id=? AND sender=? AND state='pending'",
                            (mid, uid)).fetchone()
        if not row:
            await message.answer("این پیام دیگه قابل ویرایش نیست.")
            return
        try:
            await bot.delete_message(row["recipient"], row["dest_message"])
            sent = await deliver_copy(message, row["recipient"], message_controls(mid))
            with connect() as c:
                c.execute("UPDATE messages SET dest_message=?, body=? WHERE id=?",
                          (sent.message_id, (message.text or message.caption or "پیام چندرسانه‌ای")[:500], mid))
            await message.answer("پیامت ویرایش شد ✨")
        except TelegramAPIError:
            await message.answer("ویرایش انجام نشد؛ ممکنه پیام قبلاً حذف یا دیده شده باشه.")

async def health(_request):
    return web.json_response({"status": "ok", "service": "anonymous-telegram-bot"})

async def run():
    init_db()
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000")))
    await site.start()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(run())
