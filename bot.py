import os
import time
import sqlite3
import logging
import requests

# ============== SOZLAMALAR ==============

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAIN_ADMIN_ID = 5607350126
DB_FILE = "bot_data.db"
API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
BOT_USERNAME = ""
BOT_ID = 0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN hosting sozlamalarida mavjud emas.")


# ============== TELEGRAM API ==============

def tg(method, data=None, timeout=40):
    try:
        response = requests.post(
            f"{API_URL}/{method}",
            json=data or {},
            timeout=timeout
        )
        result = response.json()

        if not result.get("ok"):
            logging.error(
                "%s xatosi: %s",
                method,
                result.get("description")
            )

        return result
    except Exception:
        logging.exception("Telegram API xatosi")
        return {"ok": False}


def send(chat_id, text, **kwargs):
    return tg("sendMessage", {
        "chat_id": chat_id,
        "text": text,
        **kwargs
    })


def is_subscribed(channel_id, user_id):
    res = tg("getChatMember", {
        "chat_id": channel_id,
        "user_id": user_id
    })
    if not res.get("ok"):
        return False
    status = res["result"].get("status", "")
    return status in ("creator", "administrator", "member", "restricted")


# ============== MA'LUMOTLAR BAZASI ==============

def db():
    conn = sqlite3.connect(DB_FILE, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                last_name TEXT DEFAULT '',
                course TEXT DEFAULT '',
                group_name TEXT DEFAULT '',
                step TEXT DEFAULT 'name',
                registered INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS reply_map (
                message_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS polls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL,
                channel_title TEXT DEFAULT '',
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                channel_message_id INTEGER,
                is_active INTEGER DEFAULT 1
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS poll_options (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                poll_id INTEGER NOT NULL,
                name TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS poll_votes (
                poll_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                option_id INTEGER NOT NULL,
                PRIMARY KEY (poll_id, user_id)
            )
        """)

        # Eski bazalar uchun migratsiya
        user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        user_migrations = {
            "username": "TEXT DEFAULT ''",
            "first_name": "TEXT DEFAULT ''",
            "last_name": "TEXT DEFAULT ''",
            "course": "TEXT DEFAULT ''",
            "group_name": "TEXT DEFAULT ''",
            "step": "TEXT DEFAULT 'name'",
            "registered": "INTEGER DEFAULT 0",
            "is_banned": "INTEGER DEFAULT 0"
        }
        for col, definition in user_migrations.items():
            if col not in user_cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")

        poll_cols = {row["name"] for row in conn.execute("PRAGMA table_info(polls)")}
        poll_migrations = {
            "channel_id": "TEXT DEFAULT ''",
            "channel_title": "TEXT DEFAULT ''",
            "description": "TEXT DEFAULT ''"
        }
        for col, definition in poll_migrations.items():
            if col not in poll_cols:
                conn.execute(f"ALTER TABLE polls ADD COLUMN {col} {definition}")


def is_admin(user_id):
    if user_id == MAIN_ADMIN_ID:
        return True
    with db() as conn:
        row = conn.execute(
            "SELECT user_id FROM admins WHERE user_id = ?",
            (user_id,)
        ).fetchone()
    return row is not None


def get_all_admins():
    with db() as conn:
        rows = conn.execute("SELECT user_id FROM admins").fetchall()
    ids = {MAIN_ADMIN_ID}
    for r in rows:
        ids.add(r["user_id"])
    return list(ids)


def get_user(user_id):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()


def set_field(user_id, field, value):
    allowed = {
        "username", "first_name", "last_name",
        "course", "group_name", "step", "registered", "is_banned"
    }
    if field not in allowed:
        return
    with db() as conn:
        conn.execute(
            f"UPDATE users SET {field} = ? WHERE user_id = ?",
            (value, user_id)
        )


def ensure_user(tg_user):
    with db() as conn:
        conn.execute("""
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username
        """, (
            tg_user["id"],
            tg_user.get("username") or "",
            tg_user.get("first_name") or ""
        ))


def save_reply_map(message_id, user_id):
    with db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO reply_map (message_id, user_id)
            VALUES (?, ?)
        """, (message_id, user_id))


def find_reply_user(message_id):
    with db() as conn:
        row = conn.execute(
            "SELECT user_id FROM reply_map WHERE message_id = ?",
            (message_id,)
        ).fetchone()
    return row["user_id"] if row else None


# ============== KANALNI TEKSHIRISH VA OVOZ BERISH ==============

admin_states = {}


def resolve_channel(message):
    """
    Admin yuborgan matn (@username yoki -100...) yoki
    kanaldan forward qilingan xabar orqali kanalni aniqlaydi.
    """
    target = None

    # 1. Kanaldan forward qilingan xabar bo'lsa
    fwd_chat = message.get("forward_from_chat")
    if not fwd_chat and message.get("forward_origin"):
        origin = message["forward_origin"]
        if origin.get("type") == "channel":
            fwd_chat = origin.get("chat")

    if fwd_chat and fwd_chat.get("type") == "channel":
        target = fwd_chat["id"]
    else:
        text = (message.get("text") or "").strip()
        if text.startswith("https://t.me/"):
            slug = text.replace("https://t.me/", "").split("/")[0].strip()
            if slug and not slug.startswith("+"):
                target = "@" + slug
        elif text.startswith("@") or (text.lstrip("-").isdigit()):
            target = text

    if not target:
        return None, None, "Kanal @username ini yozing (masalan: @Tanqidist) yoki kanaldan birorta postni Forward qiling."

    chat_res = tg("getChat", {"chat_id": target})
    if not chat_res.get("ok"):
        return None, None, "❌ Kanal topilmadi. Botni kanalga admin qilganingizni va manzil to'g'riligini tekshiring."

    chat_info = chat_res["result"]
    if chat_info.get("type") != "channel":
        return None, None, "❌ Bu kanal emas. Iltimos, aynan Telegram kanal yuboring."

    real_id = str(chat_info["id"])
    title = chat_info.get("title") or chat_info.get("username") or real_id

    # Bot kanalda admin ekanligini tekshirish
    member_res = tg("getChatMember", {"chat_id": real_id, "user_id": BOT_ID})
    if not member_res.get("ok") or member_res["result"].get("status") != "administrator":
        return None, None, f"❌ Bot «{title}» kanalida admin emas! Avval botni kanalga admin qilib qo'shing."

    return real_id, title, None


def build_poll_markup(poll_id):
    with db() as conn:
        options = conn.execute(
            "SELECT id, name FROM poll_options WHERE poll_id = ? ORDER BY id",
            (poll_id,)
        ).fetchall()

        keyboard = []
        for idx, opt in enumerate(options, start=1):
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM poll_votes WHERE poll_id = ? AND option_id = ?",
                (poll_id, opt["id"])
            ).fetchone()["c"]

            keyboard.append([{
                "text": f"{idx}. {opt['name']} — {count}",
                "callback_data": f"vote:{poll_id}:{opt['id']}"
            }])

    if BOT_USERNAME:
        keyboard.append([{
            "text": "🤖 Botga o'tish",
            "url": f"https://t.me/{BOT_USERNAME}"
        }])

    return {"inline_keyboard": keyboard}


def format_poll_text(poll_id, title, description="", is_active=1):
    with db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM poll_votes WHERE poll_id = ?",
            (poll_id,)
        ).fetchone()["c"]

    status_line = (
        "🗳 <i>Ovoz berish uchun nomzod tugmasini bosing (kanalga a'zo bo'lish shart).</i>"
        if is_active else
        "🔒 <b>Ovoz berish yakunlandi.</b>"
    )

    desc_block = f"\n\n{description}" if description else ""

    return (
        f"📊 <b>{title}</b>"
        f"{desc_block}\n\n"
        f"{status_line}\n"
        f"👥 Jami ovozlar: <b>{total}</b>"
    )


def create_and_publish_poll(channel_id, channel_title, title, description, candidates):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO polls (channel_id, channel_title, title, description, is_active) VALUES (?, ?, ?, ?, 1)",
            (channel_id, channel_title, title, description)
        )
        poll_id = cur.lastrowid

        for cand in candidates:
            conn.execute(
                "INSERT INTO poll_options (poll_id, name) VALUES (?, ?)",
                (poll_id, cand)
            )

    text = format_poll_text(poll_id, title, description, is_active=1)
    markup = build_poll_markup(poll_id)

    res = tg("sendMessage", {
        "chat_id": channel_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": markup
    })

    if res.get("ok"):
        msg_id = res["result"]["message_id"]
        with db() as conn:
            conn.execute(
                "UPDATE polls SET channel_message_id = ? WHERE id = ?",
                (msg_id, poll_id)
            )
        return True, poll_id
    return False, None


def handle_callback(callback):
    cb_id = callback["id"]
    user_id = callback["from"]["id"]
    data = callback.get("data", "")

    if not data.startswith("vote:"):
        tg("answerCallbackQuery", {"callback_query_id": cb_id})
        return

    parts = data.split(":")
    if len(parts) != 3:
        return

    poll_id = int(parts[1])
    option_id = int(parts[2])

    with db() as conn:
        poll = conn.execute(
            "SELECT * FROM polls WHERE id = ?",
            (poll_id,)
        ).fetchone()

        if not poll:
            tg("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": "So'rovnoma topilmadi.",
                "show_alert": True
            })
            return

        if not poll["is_active"]:
            tg("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": "🔒 Bu ovoz berish yakunlangan!",
                "show_alert": True
            })
            return

    target_channel = poll["channel_id"]

    if not is_subscribed(target_channel, user_id):
        tg("answerCallbackQuery", {
            "callback_query_id": cb_id,
            "text": "⚠️ Ovoz berish uchun avval kanalga a'zo bo'ling!",
            "show_alert": True
        })
        return

    with db() as conn:
        existing = conn.execute(
            "SELECT option_id FROM poll_votes WHERE poll_id = ? AND user_id = ?",
            (poll_id, user_id)
        ).fetchone()

        if existing and existing["option_id"] == option_id:
            tg("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": "Siz allaqachon bu nomzodga ovoz bergansiz ✅",
                "show_alert": False
            })
            return

        conn.execute("""
            INSERT INTO poll_votes (poll_id, user_id, option_id)
            VALUES (?, ?, ?)
            ON CONFLICT(poll_id, user_id) DO UPDATE SET
                option_id = excluded.option_id
        """, (poll_id, user_id, option_id))

        opt_row = conn.execute(
            "SELECT name FROM poll_options WHERE id = ?",
            (option_id,)
        ).fetchone()

    opt_name = opt_row["name"] if opt_row else ""
    alert_text = (
        f"🔄 Ovozingiz o'zgartirildi: {opt_name}"
        if existing else
        f"✅ Ovozingiz qabul qilindi: {opt_name}"
    )

    tg("answerCallbackQuery", {
        "callback_query_id": cb_id,
        "text": alert_text,
        "show_alert": False
    })

    if poll["channel_message_id"]:
        new_text = format_poll_text(
            poll_id,
            poll["title"],
            poll["description"] or "",
            is_active=1
        )
        new_markup = build_poll_markup(poll_id)
        tg("editMessageText", {
            "chat_id": target_channel,
            "message_id": poll["channel_message_id"],
            "text": new_text,
            "parse_mode": "HTML",
            "reply_markup": new_markup
        })


# ============== RO'YXATDAN O'TISH ==============

def ask(chat_id, step):
    prompts = {
        "name": (
            "Assalomu alaykum! 👋\n\n"
            "Xush kelibsiz!\n"
            "Botdan qulay foydalanishingiz uchun qisqa "
            "ro'yxatdan o'tamiz.\n\n"
            "✍️ Ismingizni kiriting:"
        ),
        "last_name": (
            "Rahmat! 😊\n\n"
            "Endi familiyangizni kiriting:"
        ),
        "course": (
            "🎓 Qaysi kursda tahsil olasiz?\n\n"
            "Masalan: 1-kurs.\n"
            "Agar talaba bo'lmasangiz, «Yo'q» deb yozing."
        ),
        "group_name": (
            "📚 Guruhingiz nomini kiriting.\n\n"
            "Masalan: KI-26.03.\n"
            "Guruhingiz bo'lmasa, «Yo'q» deb yozing."
        )
    }
    send(chat_id, prompts.get(step, prompts["name"]))


def full_name(user):
    first = user["first_name"] or ""
    last = user["last_name"] or ""
    return (first + " " + last).strip() or "Ko'rsatilmagan"


def finish_registration(chat_id, user_id):
    set_field(user_id, "registered", 1)
    set_field(user_id, "step", "done")

    user = get_user(user_id)
    name = full_name(user)
    course = user["course"] or "Ko'rsatilmagan"
    group_name = user["group_name"] or "Ko'rsatilmagan"
    username = "@" + user["username"] if user["username"] else "Mavjud emas"

    send(
        chat_id,
        "🎉 Ro'yxatdan muvaffaqiyatli o'tdingiz!\n\n"
        f"👤 Ism-familiya: {name}\n"
        f"🎓 Kurs: {course}\n"
        f"👥 Guruh: {group_name}\n\n"
        "Endi botdan bemalol foydalanishingiz mumkin. 💬\n"
        "Savol yoki murojaatingiz bo'lsa, xabaringizni yuboring."
    )

    admin_msg = (
        "🆕 YANGI FOYDALANUVCHI RO'YXATDAN O'TDI\n\n"
        f"👤 Ism-familiya: {name}\n"
        f"🎓 Kurs: {course}\n"
        f"👥 Guruh: {group_name}\n"
        f"🔗 Username: {username}\n"
        f"🆔 Telegram ID: {user_id}"
    )
    for adm_id in get_all_admins():
        send(adm_id, admin_msg)


def registration_step(message, user):
    user_id = message["from"]["id"]
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()

    if not text:
        send(chat_id, "Iltimos, javobingizni matn ko'rinishida yuboring.")
        return

    step = user["step"]

    if step == "name":
        set_field(user_id, "first_name", text[:100])
        set_field(user_id, "step", "last_name")
        ask(chat_id, "last_name")

    elif step == "last_name":
        set_field(user_id, "last_name", text[:100])
        set_field(user_id, "step", "course")
        ask(chat_id, "course")

    elif step == "course":
        value = "" if text.lower() in ("yo'q", "yo‘q", "yoq", "-", "нет") else text[:100]
        set_field(user_id, "course", value)
        set_field(user_id, "step", "group_name")
        ask(chat_id, "group_name")

    elif step == "group_name":
        value = "" if text.lower() in ("yo'q", "yo‘q", "yoq", "-", "нет") else text[:100]
        set_field(user_id, "group_name", value)
        finish_registration(chat_id, user_id)


# ============== FOYDALANUVCHI XABARI ==============

def forward_to_admins(message, user):
    user_id = user["user_id"]

    name = user["first_name"] or "Ko'rsatilmagan"
    surname = user["last_name"] or "Ko'rsatilmagan"
    course = user["course"] or "Ko'rsatilmagan"
    group_name = user["group_name"] or "Ko'rsatilmagan"
    username = "@" + user["username"] if user["username"] else "Mavjud emas"

    info = (
        "📩 FOYDALANUVCHIDAN YANGI MUROJAAT\n\n"
        f"👤 Ism: {name}\n"
        f"📝 Familiya: {surname}\n"
        f"🎓 Kurs: {course}\n"
        f"👥 Guruh: {group_name}\n"
        f"🔗 Username: {username}\n"
        f"🆔 Telegram ID: {user_id}\n\n"
        "💬 Foydalanuvchi yuborgan xabar quyida.\n"
        "↩️ Javob berish uchun xabar nusxasiga Reply qiling."
    )

    for adm_id in get_all_admins():
        info_result = send(adm_id, info)
        if info_result.get("ok"):
            save_reply_map(info_result["result"]["message_id"], user_id)

        copied = tg("copyMessage", {
            "chat_id": adm_id,
            "from_chat_id": message["chat"]["id"],
            "message_id": message["message_id"]
        })
        if copied.get("ok"):
            save_reply_map(copied["result"]["message_id"], user_id)


# ============== ADMIN JAVOBI VA BUYRUQLARI ==============

def admin_reply(message, admin_chat_id):
    reply = message.get("reply_to_message")

    if not reply:
        send(
            admin_chat_id,
            "Foydalanuvchiga javob berish uchun uning "
            "xabar nusxasiga Reply qiling."
        )
        return

    user_id = find_reply_user(reply["message_id"])

    if not user_id:
        send(
            admin_chat_id,
            "Foydalanuvchi aniqlanmadi. Bot yuborgan "
            "murojaat xabariga Reply qiling."
        )
        return

    if message.get("text"):
        result = send(
            user_id,
            "📩 Sizga admin tomonidan javob keldi:\n\n"
            + message["text"]
        )
    else:
        result = tg("copyMessage", {
            "chat_id": user_id,
            "from_chat_id": admin_chat_id,
            "message_id": message["message_id"]
        })

    if result.get("ok"):
        send(admin_chat_id, "✅ Javob foydalanuvchiga muvaffaqiyatli yuborildi.")
    else:
        send(
            admin_chat_id,
            "❌ Javob yuborilmadi. Foydalanuvchi botni bloklagan "
            "bo'lishi mumkin."
        )


def handle_admin_message(message):
    user_id = message["from"]["id"]
    text = (message.get("text") or "").strip()

    if text == "/cancel":
        admin_states.pop(user_id, None)
        send(user_id, "❌ Amal bekor qilindi.")
        return

    if text == "/start":
        admin_states.pop(user_id, None)
        owner_cmds = ""
        if user_id == MAIN_ADMIN_ID:
            owner_cmds = (
                "\n👑 <b>Bosh admin buyruqlari:</b>\n"
                "/addadmin ID — yangi admin qo'shish\n"
                "/deladmin ID — adminni olib tashlash\n"
                "/admins — adminlar ro'yxati\n"
            )

        send(
            user_id,
            "👋 <b>Admin paneliga xush kelibsiz!</b>\n\n"
            "🗳 /poll — istalgan kanalga ovoz berish tashlash\n"
            "📊 /results — oxirgi ovoz berish natijalari\n"
            "🔒 /stoppoll — oxirgi ovoz berishni yakunlash\n"
            "📢 /broadcast — barchaga xabar yuborish\n"
            "👥 /users — foydalanuvchilar statistikasi\n"
            "🚫 /ban ID — foydalanuvchini bloklash\n"
            "✅ /unban ID — blokdan chiqarish\n"
            f"{owner_cmds}\n"
            "💬 Murojaatga javob berish uchun xabarga <b>Reply</b> qiling.",
            parse_mode="HTML"
        )
        return

    # --- Bosh admin buyruqlari ---
    if user_id == MAIN_ADMIN_ID:
        if text.startswith("/addadmin"):
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                send(user_id, "Foydalanish: <code>/addadmin 123456789</code>", parse_mode="HTML")
                return
            new_adm = int(parts[1])
            with db() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO admins (user_id, added_by) VALUES (?, ?)",
                    (new_adm, MAIN_ADMIN_ID)
                )
            send(user_id, f"✅ <code>{new_adm}</code> adminlar ro'yxatiga qo'shildi.", parse_mode="HTML")
            send(new_adm, "🎉 Siz botga <b>Admin</b> etib tayinlandingiz! /start bosing.", parse_mode="HTML")
            return

        if text.startswith("/deladmin"):
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                send(user_id, "Foydalanish: <code>/deladmin 123456789</code>", parse_mode="HTML")
                return
            rem_adm = int(parts[1])
            if rem_adm == MAIN_ADMIN_ID:
                send(user_id, "Asosiy adminni o'chirib bo'lmaydi.")
                return
            with db() as conn:
                conn.execute("DELETE FROM admins WHERE user_id = ?", (rem_adm,))
            send(user_id, f"🗑 <code>{rem_adm}</code> adminlikdan olindi.", parse_mode="HTML")
            return

        if text == "/admins":
            admins = get_all_admins()
            lines = [f"👑 <code>{MAIN_ADMIN_ID}</code> (Asosiy admin)"]
            for a in admins:
                if a != MAIN_ADMIN_ID:
                    lines.append(f"👤 <code>{a}</code>")
            send(user_id, "🛡 <b>Adminlar ro'yxati:</b>\n\n" + "\n".join(lines), parse_mode="HTML")
            return

    # --- Ban / Unban ---
    if text.startswith("/ban"):
        parts = text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            send(user_id, "Foydalanish: <code>/ban 123456789</code>", parse_mode="HTML")
            return
        target = int(parts[1])
        if is_admin(target):
            send(user_id, "Adminni ban qilib bo'lmaydi.")
            return
        set_field(target, "is_banned", 1)
        send(user_id, f"🚫 Foydalanuvchi <code>{target}</code> bloklandi.", parse_mode="HTML")
        return

    if text.startswith("/unban"):
        parts = text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            send(user_id, "Foydalanish: <code>/unban 123456789</code>", parse_mode="HTML")
            return
        target = int(parts[1])
        set_field(target, "is_banned", 0)
        send(user_id, f"✅ Foydalanuvchi <code>{target}</code> blokdan chiqarildi.", parse_mode="HTML")
        return

    # --- Statistika ---
    if text == "/users":
        with db() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            registered = conn.execute("SELECT COUNT(*) AS n FROM users WHERE registered = 1").fetchone()["n"]
            banned = conn.execute("SELECT COUNT(*) AS n FROM users WHERE is_banned = 1").fetchone()["n"]

        send(
            user_id,
            "📊 <b>FOYDALANUVCHILAR STATISTIKASI</b>\n\n"
            f"👥 Jami foydalanuvchilar: <b>{total}</b>\n"
            f"✅ Ro'yxatdan o'tganlar: <b>{registered}</b>\n"
            f"🚫 Bloklanganlar: <b>{banned}</b>",
            parse_mode="HTML"
        )
        return

    # --- Ovoz berish natijalari ---
    if text == "/results":
        with db() as conn:
            poll = conn.execute("SELECT * FROM polls ORDER BY id DESC LIMIT 1").fetchone()
            if not poll:
                send(user_id, "Hali birorta ovoz berish o'tkazilmagan.")
                return

            options = conn.execute(
                "SELECT id, name FROM poll_options WHERE poll_id = ? ORDER BY id",
                (poll["id"],)
            ).fetchall()

            total_votes = conn.execute(
                "SELECT COUNT(*) AS c FROM poll_votes WHERE poll_id = ?",
                (poll["id"],)
            ).fetchone()["c"]

            rows_text = []
            for idx, opt in enumerate(options, start=1):
                c = conn.execute(
                    "SELECT COUNT(*) AS c FROM poll_votes WHERE poll_id = ? AND option_id = ?",
                    (poll["id"], opt["id"])
                ).fetchone()["c"]
                pct = (c / total_votes * 100) if total_votes > 0 else 0
                rows_text.append(f"{idx}. <b>{opt['name']}</b> — {c} ta ({pct:.1f}%)")

        status = "🟢 Faol" if poll["is_active"] else "🔒 Yakunlangan"
        ch_name = poll["channel_title"] or poll["channel_id"]
        send(
            user_id,
            f"📊 <b>{poll['title']}</b> ({status})\n"
            f"📢 Kanal: <b>{ch_name}</b>\n\n"
            + "\n".join(rows_text)
            + f"\n\n👥 Jami ovozlar: <b>{total_votes}</b>",
            parse_mode="HTML"
        )
        return

    # --- Ovoz berishni yakunlash ---
    if text == "/stoppoll":
        with db() as conn:
            poll = conn.execute(
                "SELECT * FROM polls WHERE is_active = 1 ORDER BY id DESC LIMIT 1"
            ).fetchone()

            if not poll:
                send(user_id, "Hozirda faol ovoz berish mavjud emas.")
                return

            conn.execute("UPDATE polls SET is_active = 0 WHERE id = ?", (poll["id"],))

        if poll["channel_message_id"] and poll["channel_id"]:
            tg("editMessageText", {
                "chat_id": poll["channel_id"],
                "message_id": poll["channel_message_id"],
                "text": format_poll_text(
                    poll["id"],
                    poll["title"],
                    poll["description"] or "",
                    is_active=0
                ),
                "parse_mode": "HTML",
                "reply_markup": build_poll_markup(poll["id"])
            })

        send(user_id, f"🔒 «{poll['title']}» ovoz berishi yakunlandi.")
        return

    # --- Broadcast (ommaviy xabar) ---
    if text == "/broadcast":
        admin_states[user_id] = {"step": "broadcast"}
        send(
            user_id,
            "📢 <b>Ommaviy xabar yuborish</b>\n\n"
            "Barcha foydalanuvchilarga yubormoqchi bo'lgan xabaringizni (matn, rasm, video) yuboring.\n"
            "Bekor qilish uchun /cancel bosing.",
            parse_mode="HTML"
        )
        return

    # --- Yangi ovoz berish yaratish ---
    if text == "/poll":
        admin_states[user_id] = {"step": "poll_channel"}
        send(
            user_id,
            "📢 <b>1/4-qadam: Kanalni tanlang</b>\n\n"
            "Ovoz berish yuboriladigan kanalning <code>@username</code> ini yozing "
            "(masalan: <code>@Tanqidist</code>) yoki o'sha kanaldan birorta postni shu yerga <b>Forward</b> qiling.\n\n"
            "<i>Eslatma: Bot o'sha kanalda admin bo'lishi kerak.</i>\n"
            "Bekor qilish uchun /cancel bosing.",
            parse_mode="HTML"
        )
        return

    # --- Bosqichli amallar ---
    state = admin_states.get(user_id)
    if state:
        step = state["step"]

        if step == "broadcast":
            admin_states.pop(user_id, None)
            with db() as conn:
                users = conn.execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()

            sent_count = 0
            for u in users:
                res = tg("copyMessage", {
                    "chat_id": u["user_id"],
                    "from_chat_id": user_id,
                    "message_id": message["message_id"]
                })
                if res.get("ok"):
                    sent_count += 1
                time.sleep(0.05)

            send(user_id, f"✅ Xabar <b>{sent_count}</b> ta foydalanuvchiga yetkazildi.", parse_mode="HTML")
            return

        if step == "poll_channel":
            ch_id, ch_title, err = resolve_channel(message)
            if err:
                send(user_id, err, parse_mode="HTML")
                return
            admin_states[user_id] = {
                "step": "poll_title",
                "channel_id": ch_id,
                "channel_title": ch_title
            }
            send(
                user_id,
                f"✅ Kanal tanlandi: <b>{ch_title}</b>\n\n"
                "🗳 <b>2/4-qadam: Sarlavha</b>\n"
                "Ovoz berish sarlavhasini yozing (masalan: <i>Eng yaxshi talaba kim?</i>):",
                parse_mode="HTML"
            )
            return

        if step == "poll_title":
            if not text:
                send(user_id, "Sarlavhani matn ko'rinishida yuboring.")
                return
            admin_states[user_id]["step"] = "poll_desc"
            admin_states[user_id]["title"] = text
            send(
                user_id,
                "📝 <b>3/4-qadam: Knopkalar tepasidagi matn (tavsif)</b>\n\n"
                "So'rovnoma nima haqida ekanligi, shartlari yoki qo'shimcha ma'lumotni yozing.\n"
                "Agar qo'shimcha matn kerak bo'lmasa, <code>-</code> belgisini yuboring.",
                parse_mode="HTML"
            )
            return

        if step == "poll_desc":
            if not text:
                send(user_id, "Matn yuboring yoki o'tkazib yuborish uchun <code>-</code> yozing.", parse_mode="HTML")
                return
            desc = "" if text == "-" else text
            admin_states[user_id]["step"] = "poll_candidates"
            admin_states[user_id]["description"] = desc
            send(
                user_id,
                "👥 <b>4/4-qadam: Nomzodlar ro'yxati</b>\n\n"
                "Nomzodlarni <b>har birini yangi qatordan</b> yozib yuboring (masalan, 10 ta odam):\n\n"
                "<i>Ali Valiyev\n"
                "Hasan Husanov\n"
                "Zarina Karimova</i>",
                parse_mode="HTML"
            )
            return

        if step == "poll_candidates":
            candidates = [line.strip() for line in text.splitlines() if line.strip()]
            if len(candidates) < 2:
                send(user_id, "Kamida 2 ta nomzod kiriting (har birini yangi qatordan).")
                return

            ch_id = state["channel_id"]
            ch_title = state["channel_title"]
            title = state["title"]
            description = state["description"]
            admin_states.pop(user_id, None)

            ok, poll_id = create_and_publish_poll(ch_id, ch_title, title, description, candidates)
            if ok:
                send(
                    user_id,
                    f"✅ Ovoz berish <b>{ch_title}</b> kanaliga muvaffaqiyatli joylandi!\n"
                    f"Nomzodlar soni: <b>{len(candidates)}</b> ta.",
                    parse_mode="HTML"
                )
            else:
                send(
                    user_id,
                    f"❌ «{ch_title}» kanaliga yuborishda xatolik! Bot kanalga xabar yuborish huquqiga ega ekanini tekshiring."
                )
            return

    admin_reply(message, user_id)


# ============== XABARLARNI QAYTA ISHLASH ==============

def handle_message(message):
    sender = message.get("from")

    if not sender or sender.get("is_bot"):
        return

    if message.get("chat", {}).get("type") != "private":
        return

    user_id = sender["id"]
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()

    if is_admin(user_id):
        handle_admin_message(message)
        return

    ensure_user(sender)
    user = get_user(user_id)

    if user["is_banned"]:
        return

    if text == "/start":
        if user["registered"]:
            send(
                chat_id,
                "Assalomu alaykum! 👋\n\n"
                "Xush kelibsiz! Siz ro'yxatdan o'tgansiz.\n"
                "Murojaatingizni yuborishingiz mumkin. 💬"
            )
        else:
            ask(chat_id, user["step"])
        return

    if not user["registered"]:
        registration_step(message, user)
        return

    forward_to_admins(message, user)

    send(
        chat_id,
        "✅ Xabaringiz adminga yetkazildi!\n\n"
        "Murojaatingiz uchun rahmat. 😊"
    )


# ============== BOTNI ISHGA TUSHIRISH ==============

def main():
    global BOT_USERNAME, BOT_ID
    init_db()

    tg("deleteWebhook", {"drop_pending_updates": False})
    me = tg("getMe")

    if not me.get("ok"):
        raise RuntimeError(
            "Bot tokeni noto'g'ri yoki Telegram bilan aloqa yo'q."
        )

    BOT_USERNAME = me["result"].get("username", "")
    BOT_ID = me["result"].get("id", 0)
    logging.info("Bot ishga tushdi: @%s", BOT_USERNAME)

    offset = None

    while True:
        try:
            params = {
                "timeout": 30,
                "allowed_updates": ["message", "callback_query"]
            }

            if offset is not None:
                params["offset"] = offset

            result = tg("getUpdates", params, timeout=40)

            if not result.get("ok"):
                time.sleep(3)
                continue

            for update in result.get("result", []):
                offset = update["update_id"] + 1

                if "message" in update:
                    try:
                        handle_message(update["message"])
                    except Exception:
                        logging.exception("Xabarni qayta ishlashda xato")

                elif "callback_query" in update:
                    try:
                        handle_callback(update["callback_query"])
                    except Exception:
                        logging.exception("Callback qayta ishlashda xato")

        except KeyboardInterrupt:
            logging.info("Bot to'xtatildi.")
            break

        except Exception:
            logging.exception("Asosiy siklda xato")
            time.sleep(3)


if __name__ == "__main__":
    init_db()
    main()
