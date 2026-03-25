import os
import sqlite3
import random
import time
import asyncio
import re
import logging
from collections import defaultdict, deque
from datetime import datetime, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatPermissions,
    ChatMemberUpdated
)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    filters
)

# Enable detailed logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.DEBUG
)
logger = logging.getLogger(__name__)

TOKEN = os.getenv("BOT_TOKEN")

# ---------------- DATABASE ----------------
db = sqlite3.connect("bot.db", check_same_thread=False)
cursor = db.cursor()

# Users table
cursor.execute(
    "CREATE TABLE IF NOT EXISTS users("
    "chat_id INTEGER, "
    "user_id INTEGER, "
    "username TEXT, "
    "PRIMARY KEY (chat_id, user_id))"
)

# Filters table
cursor.execute(
    "CREATE TABLE IF NOT EXISTS filters(chat_id INTEGER, word TEXT, reply TEXT)"
)

# Welcome table (text, image, video)
cursor.execute(
    "CREATE TABLE IF NOT EXISTS welcome(chat_id INTEGER PRIMARY KEY, text TEXT, image TEXT, video TEXT)"
)

# Warnings table
cursor.execute(
    "CREATE TABLE IF NOT EXISTS warns("
    "chat_id INTEGER, "
    "user_id INTEGER, "
    "reason TEXT, "
    "timestamp INTEGER, "
    "warned_by INTEGER)"
)

# Invite links created by users (anyone)
cursor.execute(
    "CREATE TABLE IF NOT EXISTS invite_links("
    "chat_id INTEGER, "
    "inviter_id INTEGER, "
    "invite_link TEXT UNIQUE, "
    "created_at INTEGER)"
)

# Pending invites (users who joined but haven't verified yet)
cursor.execute(
    "CREATE TABLE IF NOT EXISTS pending_invites("
    "chat_id INTEGER, "
    "user_id INTEGER, "
    "invite_link TEXT, "
    "joined_at INTEGER, "
    "PRIMARY KEY (chat_id, user_id))"
)

# Verified users (all who passed CAPTCHA, with inviter_id = 0 for direct joins)
cursor.execute(
    "CREATE TABLE IF NOT EXISTS verified_users("
    "chat_id INTEGER, "
    "user_id INTEGER, "
    "inviter_id INTEGER, "
    "verified_at INTEGER, "
    "PRIMARY KEY (chat_id, user_id))"
)

# Settings table (key-value per chat)
cursor.execute(
    "CREATE TABLE IF NOT EXISTS settings("
    "chat_id INTEGER, "
    "key TEXT, "
    "value TEXT, "
    "PRIMARY KEY (chat_id, key))"
)

db.commit()

# In‑memory CAPTCHA storage
captcha = {}

# In‑memory join rate tracking (per chat, list of timestamps)
join_timestamps = defaultdict(lambda: deque(maxlen=100))

# User state for configuration flows
# Structure: (chat_id, user_id) -> {'action': str, 'step': int, 'data': dict}
user_states = {}

# Default settings (used if no row in DB)
DEFAULT_SETTINGS = {
    'antispam': 'on',       # master switch
    'antilink': 'on',
    'antibot': 'on',
    'captcha': 'on',        # CAPTCHA on/off
    'joincap': '5',         # max joins per minute
    'mutetime': '10',       # minutes
    'captchatime': '60'     # seconds
}

def get_setting(chat_id: int, key: str) -> str:
    """Get a setting value for a chat; returns default if not set."""
    cursor.execute(
        "SELECT value FROM settings WHERE chat_id=? AND key=?",
        (chat_id, key)
    )
    row = cursor.fetchone()
    if row:
        return row[0]
    return DEFAULT_SETTINGS[key]

def set_setting(chat_id: int, key: str, value: str):
    cursor.execute(
        "INSERT OR REPLACE INTO settings (chat_id, key, value) VALUES (?,?,?)",
        (chat_id, key, value)
    )
    db.commit()

def is_antispam_enabled(chat_id: int) -> bool:
    return get_setting(chat_id, 'antispam') == 'on'

# ---------------- HELP TEXT ----------------

HELP_TEXT = """
🛡 Moderation *(Admins only)*  
/ban [reply/@username/ID] – Ban user  
/unban [reply/@username/ID] – Unban user  
/mute [reply/@username/ID] [minutes] – Mute user (default: mutetime setting)  
/unmute [reply/@username/ID] – Unmute user  

⚠️ Warnings *(Admins only)*  
/warn [reply/@username/ID] <reason> – Warn a user (auto‑mute after 3 warns)  
/warns [reply/@username/ID] – Show warning history  

📢 Report *(Anyone)*  
/report – Reply to a message to report it. Admins get Ban/Mute buttons.  

🎉 Welcome *(Admins only)*  
/setwelcome <text> – Set welcome message  
/setwelcomeimage – Reply to an image  
/setwelcomevideo – Reply to a video  
/removewelcometext /removewelcomeimage /removewelcomevideo – Remove specific welcome parts  

🚫 Filters *(Admins only)*  
/filter <word> <reply> – Add filter (case‑insensitive)  
/removefilter <word> – Remove a filter  
/delfilters – Delete all filters  

👥 Tagging *(Admins only)*  
/tagall – Tag all members  

🔗 Invites *(Anyone can create)*  
/invite – Generate tracked invite link  
/leaderboard – Show verified members grouped by inviter *(Admins only)*  
/resetleaderboard – Clear leaderboard *(Admins only)*  
/debuginvite – Debug invite links *(Admins only)*  
/testjoin – Simulate a join *(Admins only)*  

🛡 Anti‑Spam *(Admins only)*  
/antispam on/off – Master switch for all anti‑spam features  
/antilink on/off – Automatically delete links from non‑admins  
/antibot on/off – Automatically kick bots  
/joincap <number> – Max joins per minute (0 = no limit)  
/mutetime <minutes> – Default mute duration for /mute and report mute  
/captchatime <seconds> – CAPTCHA timeout (default 60)  
/settings – Show current settings  

⚙ Configure *(Admins only)*  
Use the Configure button in the group to manage all settings interactively.

🛡 CAPTCHA  
New members must solve a math problem within captchatime seconds, or they are kicked.  
*(Only the new member can solve it.)*

🛠️ Test  
/testcaptcha – Trigger a test CAPTCHA (admin only)
"""

# ---------------- ADMIN CHECK ----------------

async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    chat = update.effective_chat

    if chat.type == "private":
        return True

    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        if user.id in [admin.user.id for admin in admins]:
            return True
    except Exception as e:
        logger.error(f"Error getting admins: {e}")

    await update.message.reply_text("❌ This command is only available to admins.")
    return False

# ---------------- START ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        keyboard = [
            [InlineKeyboardButton(
                "Add Bot To Group",
                url=f"https://t.me/{context.bot.username}?startgroup=true"
            )],
            [InlineKeyboardButton("Help", callback_data="help")]
        ]
    else:
        keyboard = [
            [InlineKeyboardButton("Configure", callback_data="config")],
            [InlineKeyboardButton("Help", callback_data="help")]
        ]

    await update.message.reply_text(
        "Bot is running.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

# ---------------- HELP BUTTON & COMMAND ----------------

async def help_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(HELP_TEXT)

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT)

# ---------------- STORE USERS ----------------

async def store_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    user = update.effective_user
    chat = update.effective_chat
    try:
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat.id, user.id, user.username)
        )
        db.commit()
        logger.debug(f"Stored user {user.id} ({user.username}) in chat {chat.id}")
    except Exception as e:
        logger.error(f"Error storing user: {e}")

# ---------------- TAGALL ----------------

async def tagall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat.id
    cursor.execute(
        "SELECT DISTINCT user_id FROM users WHERE chat_id=?",
        (chat,)
    )
    members = cursor.fetchall()
    text = ""
    for m in members:
        text += f"[user](tg://user?id={m[0]}) "
    await update.message.reply_text(
        text,
        parse_mode="Markdown"
    )

# ---------------- HELPER: RESOLVE USERNAME ----------------

async def resolve_username(update: Update, context: ContextTypes.DEFAULT_TYPE, username: str):
    username = username.lstrip('@')
    chat_id = update.effective_chat.id

    cursor.execute(
        "SELECT user_id FROM users WHERE chat_id=? AND username=? COLLATE NOCASE",
        (chat_id, username)
    )
    row = cursor.fetchone()
    if row:
        logger.debug(f"Found user {row[0]} in database for @{username}")
        return row[0], None

    try:
        member = await context.bot.get_chat_member(chat_id, username)
        user_id = member.user.id
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat_id, user_id, username)
        )
        db.commit()
        logger.debug(f"Found user {user_id} via get_chat_member for @{username}")
        return user_id, None
    except Exception as e:
        logger.warning(f"get_chat_member failed for @{username}: {e}")

    try:
        chat = await context.bot.get_chat(f"@{username}")
        user_id = chat.id
        cursor.execute(
            "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
            (chat_id, user_id, username)
        )
        db.commit()
        logger.debug(f"Found user {user_id} via get_chat for @{username}")
        return user_id, None
    except Exception as e:
        logger.warning(f"get_chat failed for @{username}: {e}")

    return None, f"User @{username} not found. They must be in the group."

# ---------------- HELPER: GET TARGET USER ----------------

async def get_target_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.reply_to_message:
        return update.message.reply_to_message.from_user.id, None

    if not context.args:
        return None, "No user specified. Reply to a message, provide a numeric ID, or use @username."

    arg = context.args[0]

    try:
        return int(arg), None
    except ValueError:
        if arg.startswith('@'):
            return await resolve_username(update, context, arg)
        else:
            return None, "Invalid user identifier. Use a numeric ID, @username, or reply to a message."

# ---------------- CHECK SUPERGROUP ----------------

async def require_supergroup(update: Update) -> bool:
    chat = update.effective_chat
    if chat.type != "supergroup":
        await update.message.reply_text(
            "This command only works in **supergroups**. Please convert this group to a supergroup (by adding more members or promoting it) and try again.",
            parse_mode="Markdown"
        )
        return False
    return True

# ---------------- BAN ----------------

async def ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user_id)
        await update.message.reply_text("✅ User banned.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to ban: {e}")
        logger.error(f"Ban error: {e}")

# ---------------- UNBAN ----------------

async def unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, user_id)
        await update.message.reply_text("✅ User unbanned.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to unban: {e}")
        logger.error(f"Unban error: {e}")

# ---------------- MUTE (uses dynamic mute time) ----------------

async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not await require_supergroup(update):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    minutes = int(get_setting(update.effective_chat.id, 'mutetime'))
    if len(context.args) > 1:
        try:
            minutes = int(context.args[1])
        except ValueError:
            pass

    until = datetime.utcnow() + timedelta(minutes=minutes)
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id,
            user_id,
            ChatPermissions(can_send_messages=False),
            until_date=until
        )
        await update.message.reply_text(f"✅ User muted for {minutes} minutes.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to mute: {e}")
        logger.error(f"Mute error: {e}")

# ---------------- UNMUTE ----------------

async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not await require_supergroup(update):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id,
            user_id,
            ChatPermissions(can_send_messages=True)
        )
        await update.message.reply_text("✅ User unmuted.")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to unmute: {e}")
        logger.error(f"Unmute error: {e}")

# ---------------- WARN ----------------

WARN_LIMIT = 3
MUTE_DURATION = 60  # minutes for auto-mute after 3 warns

async def warn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    if len(context.args) < 2:
        reason = "No reason provided"
    else:
        reason = " ".join(context.args[1:])

    chat = update.effective_chat

    cursor.execute(
        "INSERT INTO warns (chat_id, user_id, reason, timestamp, warned_by) VALUES (?,?,?,?,?)",
        (chat.id, user_id, reason, int(time.time()), update.effective_user.id)
    )
    db.commit()

    cursor.execute(
        "SELECT COUNT(*) FROM warns WHERE chat_id=? AND user_id=?",
        (chat.id, user_id)
    )
    count = cursor.fetchone()[0]

    await update.message.reply_text(
        f"⚠️ User warned (warning #{count}/{WARN_LIMIT}).\nReason: {reason}"
    )

    if count >= WARN_LIMIT:
        if chat.type == "supergroup":
            until = datetime.utcnow() + timedelta(minutes=MUTE_DURATION)
            try:
                await context.bot.restrict_chat_member(
                    chat.id,
                    user_id,
                    ChatPermissions(can_send_messages=False),
                    until_date=until
                )
                await context.bot.send_message(
                    chat.id,
                    f"User has reached {WARN_LIMIT} warnings. Automatically muted for {MUTE_DURATION} minutes."
                )
            except Exception as e:
                await context.bot.send_message(chat.id, f"Failed to auto-mute: {e}")
                logger.error(f"Auto-mute error: {e}")
        else:
            await context.bot.send_message(
                chat.id,
                f"User has reached {WARN_LIMIT} warnings, but auto‑mute is only available in supergroups."
            )

# ---------------- WARNS (show warnings) ----------------

async def warns(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return

    user_id, error = await get_target_user(update, context)
    if error:
        await update.message.reply_text(error)
        return

    chat = update.effective_chat

    cursor.execute(
        "SELECT reason, timestamp, warned_by FROM warns WHERE chat_id=? AND user_id=? ORDER BY timestamp DESC",
        (chat.id, user_id)
    )
    rows = cursor.fetchall()

    if not rows:
        await update.message.reply_text("No warnings for this user.")
        return

    cursor.execute(
        "SELECT username FROM users WHERE chat_id=? AND user_id=?",
        (chat.id, user_id)
    )
    user_row = cursor.fetchone()
    username = user_row[0] if user_row else "Unknown"

    text = f"⚠️ **Warnings for {username}** (total {len(rows)}):\n\n"
    for i, (reason, ts, warned_by) in enumerate(rows, 1):
        date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        text += f"{i}. {reason} – {date} (by {warned_by})\n"

    await update.message.reply_text(text, parse_mode="Markdown")

# ---------------- REPORT COMMAND ----------------

async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.reply_to_message:
        await update.message.reply_text("Please reply to the message you want to report.")
        return

    reported_msg = update.message.reply_to_message
    reporter = update.effective_user
    chat = update.effective_chat
    reported_user = reported_msg.from_user

    keyboard = [
        [
            InlineKeyboardButton("🚫 Ban", callback_data=f"report_ban_{reported_user.id}"),
            InlineKeyboardButton("🔇 Mute", callback_data=f"report_mute_{reported_user.id}")
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        f"📢 Report from {reporter.mention_html()}:\n\n"
        f"Reported message by {reported_user.mention_html()}:\n"
        f"{reported_msg.text or '[non‑text message]'}",
        reply_markup=reply_markup,
        parse_mode=ParseMode.HTML
    )

# ---------------- REPORT CALLBACK HANDLER (uses dynamic mute time) ----------------

async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = query.from_user
    chat = query.message.chat
    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        if user.id not in [admin.user.id for admin in admins]:
            await query.answer("❌ Only admins can use these buttons.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await query.answer("❌ Failed to verify admin status.", show_alert=True)
        return

    data = query.data.split("_")
    action = data[1]
    target_user_id = int(data[2])

    try:
        if action == "ban":
            await context.bot.ban_chat_member(chat.id, target_user_id)
            await query.edit_message_text(
                f"✅ User banned by {user.mention_html()}.",
                parse_mode=ParseMode.HTML
            )
        elif action == "mute":
            minutes = int(get_setting(chat.id, 'mutetime'))
            until = datetime.utcnow() + timedelta(minutes=minutes)
            await context.bot.restrict_chat_member(
                chat.id,
                target_user_id,
                ChatPermissions(can_send_messages=False),
                until_date=until
            )
            await query.edit_message_text(
                f"🔇 User muted for {minutes} minutes by {user.mention_html()}.",
                parse_mode=ParseMode.HTML
            )
    except Exception as e:
        logger.error(f"Failed to {action} user {target_user_id}: {e}")
        await query.edit_message_text(f"❌ Failed to {action} user.")

# ---------------- FILTER ADD (case‑insensitive) ----------------

async def filter_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if len(context.args) < 2:
        await update.message.reply_text("Usage: /filter <word> <reply>")
        return
    chat = update.effective_chat.id
    word = context.args[0].lower()
    reply = " ".join(context.args[1:])
    cursor.execute(
        "INSERT INTO filters VALUES(?,?,?)",
        (chat, word, reply)
    )
    db.commit()
    await update.message.reply_text(f"✅ Filter added for word: {word}")

# ---------------- REMOVE FILTER ----------------

async def remove_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /removefilter <word>")
        return
    word = context.args[0].lower()
    chat = update.effective_chat.id
    cursor.execute(
        "DELETE FROM filters WHERE chat_id=? AND word=?",
        (chat, word)
    )
    db.commit()
    if cursor.rowcount > 0:
        await update.message.reply_text(f"✅ Filter removed for word: {word}")
    else:
        await update.message.reply_text(f"❌ No filter found for word: {word}")

# ---------------- DELETE ALL FILTERS ----------------

async def delete_filters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat.id
    cursor.execute("DELETE FROM filters WHERE chat_id=?", (chat,))
    db.commit()
    await update.message.reply_text("✅ All filters deleted for this chat.")

# ---------------- FILTER CHECK (now also handles anti‑link if enabled) ----------------

async def filter_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    chat_id = update.effective_chat.id
    user = update.effective_user
    text = update.message.text

    # Anti‑link: if enabled and user not admin, delete message if contains link
    if is_antispam_enabled(chat_id) and get_setting(chat_id, 'antilink') == 'on':
        # Simple link detection (can be improved)
        if re.search(r'https?://|t\.me/|www\.', text, re.IGNORECASE):
            try:
                admins = await context.bot.get_chat_administrators(chat_id)
                if user.id not in [admin.user.id for admin in admins]:
                    await update.message.delete()
                    logger.info(f"Deleted link message from {user.id} in chat {chat_id}")
            except Exception as e:
                logger.error(f"Failed to delete link message: {e}")

    # Filters (always run)
    text_lower = text.lower()
    cursor.execute(
        "SELECT word,reply FROM filters WHERE chat_id=?",
        (chat_id,)
    )
    rows = cursor.fetchall()
    for word, reply in rows:
        if word in text_lower:
            await update.message.reply_text(reply)

# ---------------- SETTINGS COMMANDS ----------------

async def antispam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args or context.args[0] not in ['on', 'off']:
        await update.message.reply_text("Usage: /antispam on/off")
        return
    set_setting(update.effective_chat.id, 'antispam', context.args[0])
    await update.message.reply_text(f"✅ Anti‑spam master switch turned {context.args[0]}.")

async def antilink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args or context.args[0] not in ['on', 'off']:
        await update.message.reply_text("Usage: /antilink on/off")
        return
    set_setting(update.effective_chat.id, 'antilink', context.args[0])
    await update.message.reply_text(f"✅ Link deletion turned {context.args[0]}.")

async def antibot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args or context.args[0] not in ['on', 'off']:
        await update.message.reply_text("Usage: /antibot on/off")
        return
    set_setting(update.effective_chat.id, 'antibot', context.args[0])
    await update.message.reply_text(f"✅ Bot removal turned {context.args[0]}.")

async def joincap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /joincap <number> (0 to disable)")
        return
    try:
        cap = int(context.args[0])
        if cap < 0:
            raise ValueError
        set_setting(update.effective_chat.id, 'joincap', str(cap))
        await update.message.reply_text(f"✅ Join cap set to {cap} per minute.")
    except ValueError:
        await update.message.reply_text("Please provide a valid non‑negative integer.")

async def mutetime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /mutetime <minutes>")
        return
    try:
        minutes = int(context.args[0])
        if minutes <= 0:
            raise ValueError
        set_setting(update.effective_chat.id, 'mutetime', str(minutes))
        await update.message.reply_text(f"✅ Default mute time set to {minutes} minutes.")
    except ValueError:
        await update.message.reply_text("Please provide a positive integer.")

async def captchatime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /captchatime <seconds>")
        return
    try:
        seconds = int(context.args[0])
        if seconds <= 0:
            raise ValueError
        set_setting(update.effective_chat.id, 'captchatime', str(seconds))
        await update.message.reply_text(f"✅ CAPTCHA timeout set to {seconds} seconds.")
    except ValueError:
        await update.message.reply_text("Please provide a positive integer.")

async def show_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    text = "**Current Settings:**\n\n"
    for key in DEFAULT_SETTINGS:
        value = get_setting(chat_id, key)
        text += f"• {key}: `{value}`\n"
    await update.message.reply_text(text, parse_mode="Markdown")

# ---------------- SET WELCOME (text only, preserves others) ----------------

async def set_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /setwelcome <welcome text>")
        return
    text = " ".join(context.args)
    chat_id = update.effective_chat.id

    cursor.execute("SELECT 1 FROM welcome WHERE chat_id=?", (chat_id,))
    if cursor.fetchone():
        cursor.execute("UPDATE welcome SET text=? WHERE chat_id=?", (text, chat_id))
    else:
        cursor.execute("INSERT INTO welcome (chat_id, text) VALUES (?,?)", (chat_id, text))
    db.commit()
    await update.message.reply_text("✅ Welcome message saved. (Image/video unchanged)")

# ---------------- SET WELCOME IMAGE (preserves text/video) ----------------

async def set_welcome_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not update.message.reply_to_message:
        await update.message.reply_text("Please reply to an image.")
        return
    photo = update.message.reply_to_message.photo
    if not photo:
        await update.message.reply_text("That's not an image. Reply to a photo.")
        return
    file_id = photo[-1].file_id
    chat_id = update.effective_chat.id

    cursor.execute("SELECT 1 FROM welcome WHERE chat_id=?", (chat_id,))
    if cursor.fetchone():
        cursor.execute("UPDATE welcome SET image=? WHERE chat_id=?", (file_id, chat_id))
    else:
        cursor.execute("INSERT INTO welcome (chat_id, image) VALUES (?,?)", (chat_id, file_id))
    db.commit()
    await update.message.reply_text("✅ Welcome image saved. (Text/video unchanged)")

# ---------------- SET WELCOME VIDEO (preserves text/image) ----------------

async def set_welcome_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not update.message.reply_to_message:
        await update.message.reply_text("Please reply to a video.")
        return
    video = update.message.reply_to_message.video
    if not video:
        await update.message.reply_text("That's not a video. Reply to a video.")
        return
    file_id = video.file_id
    chat_id = update.effective_chat.id

    cursor.execute("SELECT 1 FROM welcome WHERE chat_id=?", (chat_id,))
    if cursor.fetchone():
        cursor.execute("UPDATE welcome SET video=? WHERE chat_id=?", (file_id, chat_id))
    else:
        cursor.execute("INSERT INTO welcome (chat_id, video) VALUES (?,?)", (chat_id, file_id))
    db.commit()
    await update.message.reply_text("✅ Welcome video saved. (Text/image unchanged)")

# ---------------- REMOVE WELCOME TEXT ----------------

async def remove_welcome_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    cursor.execute("UPDATE welcome SET text = NULL WHERE chat_id=?", (chat_id,))
    db.commit()
    await update.message.reply_text("✅ Welcome text removed. (Image/video unchanged)")

# ---------------- REMOVE WELCOME IMAGE ----------------

async def remove_welcome_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    cursor.execute("UPDATE welcome SET image = NULL WHERE chat_id=?", (chat_id,))
    db.commit()
    await update.message.reply_text("✅ Welcome image removed. (Text/video unchanged)")

# ---------------- REMOVE WELCOME VIDEO ----------------

async def remove_welcome_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    cursor.execute("UPDATE welcome SET video = NULL WHERE chat_id=?", (chat_id,))
    db.commit()
    await update.message.reply_text("✅ Welcome video removed. (Text/image unchanged)")

# ---------------- SEND WELCOME (after CAPTCHA) ----------------

async def send_welcome(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE):
    cursor.execute(
        "SELECT text, image, video FROM welcome WHERE chat_id=?",
        (chat_id,)
    )
    row = cursor.fetchone()
    if not row or (not row[0] and not row[1] and not row[2]):
        logger.debug(f"No welcome set for chat {chat_id}")
        return

    text, image, video = row
    try:
        user = await context.bot.get_chat_member(chat_id, user_id)
        mention = user.user.mention_html()
    except:
        mention = f"<a href='tg://user?id={user_id}'>User</a>"

    if video:
        caption = text.format(user=mention) if text else mention
        await context.bot.send_video(
            chat_id=chat_id,
            video=video,
            caption=caption,
            parse_mode=ParseMode.HTML
        )
        logger.info(f"Sent welcome video to user {user_id} in chat {chat_id}")
    elif image:
        caption = text.format(user=mention) if text else mention
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=image,
            caption=caption,
            parse_mode=ParseMode.HTML
        )
        logger.info(f"Sent welcome image to user {user_id} in chat {chat_id}")
    elif text:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text.format(user=mention),
            parse_mode=ParseMode.HTML
        )
        logger.info(f"Sent welcome text to user {user_id} in chat {chat_id}")

# ---------------- INVITE COMMAND ----------------

async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    try:
        link = await context.bot.create_chat_invite_link(
            chat_id=chat.id,
            name=f"user_{user.id}_{int(time.time())}"
        )
        invite_url = link.invite_link
    except Exception as e:
        logger.error(f"Invite creation failed: {e}")
        await update.message.reply_text("❌ Failed to create invite link.")
        return

    cursor.execute(
        "INSERT INTO invite_links (chat_id, inviter_id, invite_link, created_at) VALUES (?,?,?,?)",
        (chat.id, user.id, invite_url, int(time.time()))
    )
    db.commit()
    await update.message.reply_text(
        f"✅ Invite link created:\n{invite_url}\n\nAnyone joining with this link will count toward your invites."
    )

# ---------------- LEADERBOARD (Admin only) ----------------

async def leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat

    cursor.execute(
        "SELECT inviter_id, COUNT(*) FROM verified_users WHERE chat_id=? GROUP BY inviter_id ORDER BY COUNT(*) DESC",
        (chat.id,)
    )
    rows = cursor.fetchall()

    if not rows:
        await update.message.reply_text("📊 No verified members yet.")
        return

    text = "📊 **Leaderboard (verified members)**\n\n"
    for inviter_id, count in rows:
        if inviter_id == 0:
            name = "Direct Joins"
        else:
            cursor.execute(
                "SELECT username FROM users WHERE chat_id=? AND user_id=?",
                (chat.id, inviter_id)
            )
            user_row = cursor.fetchone()
            if user_row and user_row[0]:
                name = f"@{user_row[0]}"
            else:
                name = f"`{inviter_id}`"
        text += f"{name}: **{count}**\n"

    await update.message.reply_text(text, parse_mode="Markdown")

# ---------------- RESET LEADERBOARD (Admin only) ----------------

async def reset_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat

    cursor.execute("DELETE FROM verified_users WHERE chat_id=?", (chat.id,))
    cursor.execute("DELETE FROM pending_invites WHERE chat_id=?", (chat.id,))
    db.commit()
    await update.message.reply_text("✅ Leaderboard reset. All verified records have been cleared.")

# ---------------- DEBUG INVITE (Admin only) ----------------

async def debug_invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat

    text = "🔍 **Debug Invite Info**\n\n"
    
    cursor.execute(
        "SELECT inviter_id, invite_link, created_at FROM invite_links WHERE chat_id=? ORDER BY created_at DESC",
        (chat.id,)
    )
    links = cursor.fetchall()
    if links:
        text += "**Stored Invite Links:**\n"
        for inviter_id, link, ts in links:
            date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            cursor.execute(
                "SELECT username FROM users WHERE chat_id=? AND user_id=?",
                (chat.id, inviter_id)
            )
            user_row = cursor.fetchone()
            if user_row and user_row[0]:
                inviter = f"@{user_row[0]}"
            else:
                inviter = f"`{inviter_id}`"
            text += f"• {link}\n  (by {inviter} at {date})\n"
    else:
        text += "No invite links created in this chat.\n"

    cursor.execute(
        "SELECT user_id, invite_link, joined_at FROM pending_invites WHERE chat_id=? ORDER BY joined_at DESC",
        (chat.id,)
    )
    pending = cursor.fetchall()
    if pending:
        text += "\n**Pending Invites (joined but not verified):**\n"
        for user_id, link, ts in pending:
            date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            text += f"• User `{user_id}` joined via {link} at {date}\n"
    else:
        text += "\nNo pending invites.\n"

    await update.message.reply_text(text, parse_mode="Markdown")

# ---------------- TEST JOIN (Admin only) ----------------

async def test_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /testjoin <invite_link>")
        return
    invite_link = context.args[0]
    chat = update.effective_chat
    user = update.effective_user
    joined_at = int(time.time())

    logger.info(f"🧪 TEST JOIN: Simulating join for user {user.id} via {invite_link}")
    cursor.execute(
        "INSERT OR REPLACE INTO pending_invites (chat_id, user_id, invite_link, joined_at) VALUES (?,?,?,?)",
        (chat.id, user.id, invite_link, joined_at)
    )
    db.commit()
    await update.message.reply_text("✅ Test join recorded. Now solve a CAPTCHA to see if attribution works.")

# ---------------- TRACK JOIN ----------------

async def track_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.chat_member:
        return
    cmu = update.chat_member
    old_status = cmu.old_chat_member.status
    new_status = cmu.new_chat_member.status

    if old_status in [ChatMemberStatus.LEFT, ChatMemberStatus.KICKED] and new_status == ChatMemberStatus.MEMBER:
        user = cmu.new_chat_member.user
        chat = cmu.chat
        invite_link = cmu.invite_link.invite_link if cmu.invite_link else None
        joined_at = int(time.time())

        logger.info(f"JOIN DETECTED user={user.id} invite={invite_link}")

        cursor.execute(
            "INSERT OR REPLACE INTO pending_invites (chat_id, user_id, invite_link, joined_at) VALUES (?,?,?,?)",
            (chat.id, user.id, invite_link, joined_at)
        )
        db.commit()

# ---------------- ADD VERIFIED USER ----------------

def add_verified_user(chat_id: int, user_id: int):
    cursor.execute(
        "SELECT invite_link FROM pending_invites WHERE chat_id=? AND user_id=?",
        (chat_id, user_id)
    )
    row = cursor.fetchone()
    inviter_id = 0
    if row and row[0]:
        invite_link = row[0]
        cursor.execute(
            "SELECT inviter_id FROM invite_links WHERE invite_link=?",
            (invite_link,)
        )
        inviter = cursor.fetchone()
        if inviter:
            inviter_id = inviter[0]

    cursor.execute(
        "DELETE FROM pending_invites WHERE chat_id=? AND user_id=?",
        (chat_id, user_id)
    )
    cursor.execute(
        "INSERT OR REPLACE INTO verified_users (chat_id, user_id, inviter_id, verified_at) VALUES (?,?,?,?)",
        (chat_id, user_id, inviter_id, int(time.time()))
    )
    db.commit()

# ---------------- TEST CAPTCHA ----------------

async def test_captcha(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    user = update.effective_user
    chat = update.effective_chat

    a = random.randint(1, 9)
    b = random.randint(1, 9)
    answer = a + b
    options = [answer, answer+1, answer-1]
    random.shuffle(options)
    buttons = [
        [
            InlineKeyboardButton(str(options[0]), callback_data=f"cap_{user.id}_{options[0]}"),
            InlineKeyboardButton(str(options[1]), callback_data=f"cap_{user.id}_{options[1]}"),
            InlineKeyboardButton(str(options[2]), callback_data=f"cap_{user.id}_{options[2]}")
        ]
    ]

    try:
        await context.bot.restrict_chat_member(
            chat.id,
            user.id,
            ChatPermissions(can_send_messages=False)
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to restrict: {e}")
        return

    try:
        # Use dynamic CAPTCHA time
        captcha_time = int(get_setting(chat.id, 'captchatime'))
        msg = await context.bot.send_message(
            chat.id,
            f"{user.first_name} (test CAPTCHA), solve {a}+{b} ({captcha_time} seconds):",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to send CAPTCHA: {e}")
        return

    task = asyncio.create_task(captcha_timeout(chat.id, user.id, context, captcha_time))
    captcha[user.id] = {
        'answer': answer,
        'chat_id': chat.id,
        'task': task,
        'message_id': msg.message_id
    }
    await update.message.reply_text(f"✅ Test CAPTCHA sent. Please solve it within {captcha_time} seconds.")

# ---------------- CAPTCHA TIMEOUT (now uses dynamic timeout) ----------------

async def captcha_timeout(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE, timeout: int):
    await asyncio.sleep(timeout)
    if user_id in captcha:
        try:
            await context.bot.ban_chat_member(chat_id, user_id)
            await context.bot.unban_chat_member(chat_id, user_id)
            await context.bot.send_message(chat_id, f"User {user_id} was kicked for CAPTCHA timeout.")
            logger.info(f"Kicked user {user_id} for CAPTCHA timeout")
        except Exception as e:
            logger.error(f"Failed to kick user {user_id} for CAPTCHA timeout: {e}")
        finally:
            captcha.pop(user_id, None)
            cursor.execute("DELETE FROM pending_invites WHERE chat_id=? AND user_id=?", (chat_id, user_id))
            db.commit()

# ---------------- NEW MEMBER CAPTCHA (with extensive logging) ----------------

async def new_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.debug("new_member handler triggered")
    chat = update.effective_chat
    chat_id = chat.id
    if not update.message.new_chat_members:
        logger.debug("No new_chat_members in message")
        return

    # Check bot permissions
    try:
        bot_member = await context.bot.get_chat_member(chat_id, context.bot.id)
        if not bot_member.can_restrict_members:
            logger.warning(f"Bot lacks permission to restrict members in {chat_id}")
            await context.bot.send_message(chat_id, "⚠️ Please grant me **Restrict Members** permission to enable CAPTCHA.")
            return
    except Exception as e:
        logger.error(f"Failed to get bot member info: {e}")
        return

    for user in update.message.new_chat_members:
        if user.id == context.bot.id:
            logger.debug("Bot joined, ignoring")
            continue

        # Anti‑bot: if enabled and user is a bot, kick immediately
        if is_antispam_enabled(chat_id) and get_setting(chat_id, 'antibot') == 'on' and user.is_bot:
            try:
                await context.bot.ban_chat_member(chat_id, user.id)
                await context.bot.unban_chat_member(chat_id, user.id)
                await context.bot.send_message(chat_id, f"🤖 Bot {user.full_name} was kicked.")
                logger.info(f"Kicked bot {user.id} from chat {chat_id}")
            except Exception as e:
                logger.error(f"Failed to kick bot {user.id}: {e}")
            continue

        # Join rate limiting
        if is_antispam_enabled(chat_id):
            cap = int(get_setting(chat_id, 'joincap'))
            if cap > 0:
                now = time.time()
                # Clean old timestamps
                while join_timestamps[chat_id] and join_timestamps[chat_id][0] < now - 60:
                    join_timestamps[chat_id].popleft()
                if len(join_timestamps[chat_id]) >= cap:
                    # Too many joins, kick this user
                    try:
                        await context.bot.ban_chat_member(chat_id, user.id)
                        await context.bot.unban_chat_member(chat_id, user.id)
                        await context.bot.send_message(chat_id, f"⚠️ Join rate limit exceeded. User {user.full_name} was kicked.")
                        logger.info(f"Kicked user {user.id} due to join rate limit in chat {chat_id}")
                    except Exception as e:
                        logger.error(f"Failed to kick user {user.id} for rate limit: {e}")
                    continue
                join_timestamps[chat_id].append(now)

        # CAPTCHA handling (if enabled)
        if get_setting(chat_id, 'captcha') == 'on':
            logger.info(f"New member detected: {user.id} ({user.username})")

            # Store user
            try:
                cursor.execute(
                    "INSERT OR REPLACE INTO users(chat_id, user_id, username) VALUES (?,?,?)",
                    (chat_id, user.id, user.username)
                )
                db.commit()
                logger.debug(f"Stored new member {user.id} in database")
            except Exception as e:
                logger.error(f"Failed to store user {user.id}: {e}")

            # Generate CAPTCHA
            a = random.randint(1, 9)
            b = random.randint(1, 9)
            answer = a + b
            options = [answer, answer+1, answer-1]
            random.shuffle(options)
            buttons = [
                [
                    InlineKeyboardButton(str(options[0]), callback_data=f"cap_{user.id}_{options[0]}"),
                    InlineKeyboardButton(str(options[1]), callback_data=f"cap_{user.id}_{options[1]}"),
                    InlineKeyboardButton(str(options[2]), callback_data=f"cap_{user.id}_{options[2]}")
                ]
            ]

            try:
                await context.bot.restrict_chat_member(
                    chat_id,
                    user.id,
                    ChatPermissions(can_send_messages=False)
                )
                logger.debug(f"Muted user {user.id}")
            except Exception as e:
                logger.error(f"Failed to restrict new member {user.id}: {e}")
                await context.bot.send_message(chat_id, f"❌ Could not restrict {user.first_name}. Make sure I'm admin.")
                continue

            try:
                captcha_time = int(get_setting(chat_id, 'captchatime'))
                msg = await context.bot.send_message(
                    chat_id,
                    f"{user.first_name}, solve {a}+{b} to prove you're human ({captcha_time} seconds):",
                    reply_markup=InlineKeyboardMarkup(buttons)
                )
                logger.info(f"CAPTCHA sent to {user.id} in chat {chat_id}")
            except Exception as e:
                logger.error(f"Failed to send CAPTCHA to {chat_id}: {e}")
                continue

            task = asyncio.create_task(captcha_timeout(chat_id, user.id, context, captcha_time))
            captcha[user.id] = {
                'answer': answer,
                'chat_id': chat_id,
                'task': task,
                'message_id': msg.message_id
            }
            logger.debug(f"CAPTCHA stored for {user.id}, timeout task started")
        else:
            # CAPTCHA disabled – just let them in
            logger.info(f"CAPTCHA disabled, user {user.id} joined freely.")
            # Optionally send welcome even without CAPTCHA? Only if you want.
            # But the user wants CAPTCHA on, so we skip.

# ---------------- CAPTCHA BUTTON HANDLER ----------------

async def captcha_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data.split("_")
    uid = int(data[1])
    ans = int(data[2])

    if query.from_user.id != uid:
        await query.answer("❌ This CAPTCHA is not for you!", show_alert=True)
        logger.warning(f"User {query.from_user.id} tried to solve CAPTCHA for user {uid}")
        return

    user_data = captcha.get(uid)
    if not user_data:
        await query.edit_message_text("⏰ This CAPTCHA has expired or already been solved.")
        return

    if user_data['answer'] == ans:
        try:
            await context.bot.restrict_chat_member(
                user_data['chat_id'],
                uid,
                ChatPermissions(can_send_messages=True)
            )
            await query.edit_message_text("✅ Verification successful! You can now speak.")
            user_data['task'].cancel()
            captcha.pop(uid, None)

            add_verified_user(user_data['chat_id'], uid)
            await send_welcome(user_data['chat_id'], uid, context)

            logger.info(f"User {uid} solved CAPTCHA correctly and added to verified_users")
        except Exception as e:
            logger.error(f"Failed to unrestrict user {uid}: {e}")
            await query.edit_message_text("❌ Verification failed due to bot permissions.")
    else:
        await query.answer("❌ Wrong answer, try again!", show_alert=True)

# ---------------- CONFIGURATION PANEL (full interactive) ----------------

async def configure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main configuration menu."""
    query = update.callback_query
    if query:
        user = query.from_user
        chat = query.message.chat
    else:
        # Called as command? We'll handle as callback only.
        return

    # Admin check
    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        if user.id not in [admin.user.id for admin in admins]:
            await query.answer("❌ Only admins can configure the bot.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await query.answer("❌ Failed to verify admin status.", show_alert=True)
        return

    await query.answer()
    keyboard = [
        [InlineKeyboardButton("🎉 Welcome", callback_data="config_welcome")],
        [InlineKeyboardButton("🚫 Filters", callback_data="config_filters")],
        [InlineKeyboardButton("🛡 Protection", callback_data="config_protection")],
        [InlineKeyboardButton("🔙 Back", callback_data="config_main")]
    ]
    await query.edit_message_text(
        "**Configuration Panel**\nChoose a category:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

async def config_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    user = query.from_user

    # Admin check
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        if user.id not in [admin.user.id for admin in admins]:
            await query.answer("❌ Only admins can configure.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await query.answer("❌ Failed to verify admin.", show_alert=True)
        return

    # Get current welcome info
    cursor.execute("SELECT text, image, video FROM welcome WHERE chat_id=?", (chat_id,))
    row = cursor.fetchone()
    text_status = "✅ Set" if row and row[0] else "❌ Not set"
    image_status = "✅ Set" if row and row[1] else "❌ Not set"
    video_status = "✅ Set" if row and row[2] else "❌ Not set"

    info = f"**Welcome Settings**\n\nText: {text_status}\nImage: {image_status}\nVideo: {video_status}"
    keyboard = [
        [InlineKeyboardButton("✏️ Set Text", callback_data="set_welcome_text")],
        [InlineKeyboardButton("🖼️ Set Image", callback_data="set_welcome_image")],
        [InlineKeyboardButton("🎥 Set Video", callback_data="set_welcome_video")],
        [InlineKeyboardButton("❌ Remove Text", callback_data="remove_welcome_text")],
        [InlineKeyboardButton("❌ Remove Image", callback_data="remove_welcome_image")],
        [InlineKeyboardButton("❌ Remove Video", callback_data="remove_welcome_video")],
        [InlineKeyboardButton("🔙 Back", callback_data="config")]
    ]
    await query.edit_message_text(
        info,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

async def config_filters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    user = query.from_user

    # Admin check
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        if user.id not in [admin.user.id for admin in admins]:
            await query.answer("❌ Only admins can configure.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await query.answer("❌ Failed to verify admin.", show_alert=True)
        return

    # List filters
    cursor.execute("SELECT word, reply FROM filters WHERE chat_id=?", (chat_id,))
    filters = cursor.fetchall()
    if filters:
        filter_text = "**Current Filters:**\n"
        for word, reply in filters:
            filter_text += f"• `{word}` → {reply}\n"
    else:
        filter_text = "No filters set."

    keyboard = [
        [InlineKeyboardButton("➕ Add Filter", callback_data="add_filter")],
    ]
    # Add delete buttons for each filter
    for word, _ in filters:
        keyboard.append([InlineKeyboardButton(f"❌ Delete '{word}'", callback_data=f"delete_filter_{word}")])
    if filters:
        keyboard.append([InlineKeyboardButton("🗑️ Delete All", callback_data="delete_all_filters")])
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="config")])

    await query.edit_message_text(
        filter_text,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

async def config_protection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    user = query.from_user

    # Admin check
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        if user.id not in [admin.user.id for admin in admins]:
            await query.answer("❌ Only admins can configure.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await query.answer("❌ Failed to verify admin.", show_alert=True)
        return

    # Get current settings
    antispam = get_setting(chat_id, 'antispam')
    antilink = get_setting(chat_id, 'antilink')
    antibot = get_setting(chat_id, 'antibot')
    captcha_enabled = get_setting(chat_id, 'captcha')
    joincap = get_setting(chat_id, 'joincap')
    mutetime = get_setting(chat_id, 'mutetime')
    captchatime = get_setting(chat_id, 'captchatime')

    info = (
        f"**Protection Settings**\n\n"
        f"🛡️ Anti‑spam master: `{antispam}`\n"
        f"🔗 Anti‑link: `{antilink}`\n"
        f"🤖 Anti‑bot: `{antibot}`\n"
        f"🧩 CAPTCHA: `{captcha_enabled}`\n"
        f"👥 Join cap: `{joincap}` per minute\n"
        f"⏱️ Mute time: `{mutetime}` minutes\n"
        f"⏳ CAPTCHA time: `{captchatime}` seconds"
    )

    keyboard = [
        [InlineKeyboardButton(f"🛡️ Anti‑spam: {antispam}", callback_data="toggle_antispam")],
        [InlineKeyboardButton(f"🔗 Anti‑link: {antilink}", callback_data="toggle_antilink")],
        [InlineKeyboardButton(f"🤖 Anti‑bot: {antibot}", callback_data="toggle_antibot")],
        [InlineKeyboardButton(f"🧩 CAPTCHA: {captcha_enabled}", callback_data="toggle_captcha")],
        [InlineKeyboardButton(f"👥 Join cap: {joincap}", callback_data="set_joincap")],
        [InlineKeyboardButton(f"⏱️ Mute time: {mutetime}", callback_data="set_mutetime")],
        [InlineKeyboardButton(f"⏳ CAPTCHA time: {captchatime}", callback_data="set_captchatime")],
        [InlineKeyboardButton("🔙 Back", callback_data="config")]
    ]
    await query.edit_message_text(
        info,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

# ---------------- CONFIG CALLBACK HANDLERS ----------------

async def config_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    user_id = query.from_user.id
    chat_id = query.message.chat.id

    # Verify admin for all config actions
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        if user_id not in [admin.user.id for admin in admins]:
            await query.answer("❌ Only admins can configure.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await query.answer("❌ Failed to verify admin.", show_alert=True)
        return

    # Handle navigation
    if data == "config":
        await configure(update, context)
    elif data == "config_welcome":
        await config_welcome(update, context)
    elif data == "config_filters":
        await config_filters(update, context)
    elif data == "config_protection":
        await config_protection(update, context)

    # Welcome actions
    elif data == "set_welcome_text":
        await query.answer()
        await query.edit_message_text(
            "Please send the new welcome text now.\n\n"
            "Use `{user}` to mention the new member.\n"
            "Example: `Welcome {user} to the group!`",
            parse_mode=ParseMode.MARKDOWN
        )
        user_states[(chat_id, user_id)] = {'action': 'set_welcome_text', 'step': 1}

    elif data == "set_welcome_image":
        await query.answer()
        await query.edit_message_text(
            "Please reply to the image you want to set as welcome image."
        )
        user_states[(chat_id, user_id)] = {'action': 'set_welcome_image', 'step': 1}

    elif data == "set_welcome_video":
        await query.answer()
        await query.edit_message_text(
            "Please reply to the video you want to set as welcome video."
        )
        user_states[(chat_id, user_id)] = {'action': 'set_welcome_video', 'step': 1}

    elif data == "remove_welcome_text":
        cursor.execute("UPDATE welcome SET text = NULL WHERE chat_id=?", (chat_id,))
        db.commit()
        await query.answer("✅ Welcome text removed.", show_alert=False)
        await config_welcome(update, context)

    elif data == "remove_welcome_image":
        cursor.execute("UPDATE welcome SET image = NULL WHERE chat_id=?", (chat_id,))
        db.commit()
        await query.answer("✅ Welcome image removed.", show_alert=False)
        await config_welcome(update, context)

    elif data == "remove_welcome_video":
        cursor.execute("UPDATE welcome SET video = NULL WHERE chat_id=?", (chat_id,))
        db.commit()
        await query.answer("✅ Welcome video removed.", show_alert=False)
        await config_welcome(update, context)

    # Filter actions
    elif data == "add_filter":
        await query.answer()
        await query.edit_message_text(
            "Please send the word you want to filter (e.g., `spam`)."
        )
        user_states[(chat_id, user_id)] = {'action': 'add_filter_word', 'step': 1}

    elif data.startswith("delete_filter_"):
        word = data[14:]  # length of "delete_filter_"
        cursor.execute("DELETE FROM filters WHERE chat_id=? AND word=?", (chat_id, word))
        db.commit()
        await query.answer(f"✅ Filter '{word}' deleted.", show_alert=False)
        await config_filters(update, context)

    elif data == "delete_all_filters":
        cursor.execute("DELETE FROM filters WHERE chat_id=?", (chat_id,))
        db.commit()
        await query.answer("✅ All filters deleted.", show_alert=False)
        await config_filters(update, context)

    # Protection toggles
    elif data == "toggle_antispam":
        current = get_setting(chat_id, 'antispam')
        new = 'off' if current == 'on' else 'on'
        set_setting(chat_id, 'antispam', new)
        await query.answer(f"Anti‑spam master toggled to {new}.", show_alert=False)
        await config_protection(update, context)

    elif data == "toggle_antilink":
        current = get_setting(chat_id, 'antilink')
        new = 'off' if current == 'on' else 'on'
        set_setting(chat_id, 'antilink', new)
        await query.answer(f"Link deletion toggled to {new}.", show_alert=False)
        await config_protection(update, context)

    elif data == "toggle_antibot":
        current = get_setting(chat_id, 'antibot')
        new = 'off' if current == 'on' else 'on'
        set_setting(chat_id, 'antibot', new)
        await query.answer(f"Bot removal toggled to {new}.", show_alert=False)
        await config_protection(update, context)

    elif data == "toggle_captcha":
        current = get_setting(chat_id, 'captcha')
        new = 'off' if current == 'on' else 'on'
        set_setting(chat_id, 'captcha', new)
        await query.answer(f"CAPTCHA toggled to {new}.", show_alert=False)
        await config_protection(update, context)

    elif data == "set_joincap":
        await query.answer()
        await query.edit_message_text(
            "Please send the new join cap (number of joins per minute, 0 to disable)."
        )
        user_states[(chat_id, user_id)] = {'action': 'set_joincap', 'step': 1}

    elif data == "set_mutetime":
        await query.answer()
        await query.edit_message_text(
            "Please send the new default mute time in minutes (positive integer)."
        )
        user_states[(chat_id, user_id)] = {'action': 'set_mutetime', 'step': 1}

    elif data == "set_captchatime":
        await query.answer()
        await query.edit_message_text(
            "Please send the new CAPTCHA timeout in seconds (positive integer)."
        )
        user_states[(chat_id, user_id)] = {'action': 'set_captchatime', 'step': 1}

    else:
        await query.answer("Unknown action.", show_alert=True)

# ---------------- MESSAGE HANDLER FOR CONFIGURATION INPUT ----------------

async def handle_config_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle text, photo, video messages when a user is in a configuration state."""
    if update.message is None:
        return
    user = update.effective_user
    chat = update.effective_chat
    key = (chat.id, user.id)
    if key not in user_states:
        return

    logger.debug(f"Config input from user {user.id} in chat {chat.id}, state: {user_states[key]}")

    state = user_states[key]
    action = state['action']

    # Verify admin again (in case permissions changed)
    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        if user.id not in [admin.user.id for admin in admins]:
            await update.message.reply_text("❌ You are no longer an admin. Action cancelled.")
            del user_states[key]
            return
    except Exception as e:
        logger.error(f"Error checking admin: {e}")
        await update.message.reply_text("❌ Failed to verify admin status. Action cancelled.")
        del user_states[key]
        return

    if action == 'set_welcome_text':
        text = update.message.text
        if not text:
            await update.message.reply_text("❌ No text received. Cancelled.")
            del user_states[key]
            return
        # Save text
        cursor.execute("SELECT 1 FROM welcome WHERE chat_id=?", (chat.id,))
        if cursor.fetchone():
            cursor.execute("UPDATE welcome SET text=? WHERE chat_id=?", (text, chat.id))
        else:
            cursor.execute("INSERT INTO welcome (chat_id, text) VALUES (?,?)", (chat.id, text))
        db.commit()
        await update.message.reply_text("✅ Welcome text saved.")
        del user_states[key]
        # Return to welcome menu
        await show_welcome_menu(update, context, chat.id, user.id)

    elif action == 'set_welcome_image':
        photo = update.message.photo
        if not photo:
            await update.message.reply_text("❌ No image received. Cancelled.")
            del user_states[key]
            return
        file_id = photo[-1].file_id
        cursor.execute("SELECT 1 FROM welcome WHERE chat_id=?", (chat.id,))
        if cursor.fetchone():
            cursor.execute("UPDATE welcome SET image=? WHERE chat_id=?", (file_id, chat.id))
        else:
            cursor.execute("INSERT INTO welcome (chat_id, image) VALUES (?,?)", (chat.id, file_id))
        db.commit()
        await update.message.reply_text("✅ Welcome image saved.")
        del user_states[key]
        await show_welcome_menu(update, context, chat.id, user.id)

    elif action == 'set_welcome_video':
        video = update.message.video
        if not video:
            await update.message.reply_text("❌ No video received. Cancelled.")
            del user_states[key]
            return
        file_id = video.file_id
        cursor.execute("SELECT 1 FROM welcome WHERE chat_id=?", (chat.id,))
        if cursor.fetchone():
            cursor.execute("UPDATE welcome SET video=? WHERE chat_id=?", (file_id, chat.id))
        else:
            cursor.execute("INSERT INTO welcome (chat_id, video) VALUES (?,?)", (chat.id, file_id))
        db.commit()
        await update.message.reply_text("✅ Welcome video saved.")
        del user_states[key]
        await show_welcome_menu(update, context, chat.id, user.id)

    elif action == 'add_filter_word':
        word = update.message.text.lower().strip()
        if not word:
            await update.message.reply_text("❌ No word received. Cancelled.")
            del user_states[key]
            return
        # Store word and wait for reply
        user_states[key] = {'action': 'add_filter_reply', 'word': word, 'step': 2}
        await update.message.reply_text(f"Now send the reply for the word `{word}`.", parse_mode=ParseMode.MARKDOWN)

    elif action == 'add_filter_reply':
        reply = update.message.text
        if not reply:
            await update.message.reply_text("❌ No reply received. Cancelled.")
            del user_states[key]
            return
        word = state['word']
        cursor.execute(
            "INSERT INTO filters (chat_id, word, reply) VALUES (?,?,?)",
            (chat.id, word, reply)
        )
        db.commit()
        await update.message.reply_text(f"✅ Filter added: `{word}` → {reply}")
        del user_states[key]
        # Return to filters menu
        await show_filters_menu(update, context, chat.id, user.id)

    elif action == 'set_joincap':
        try:
            cap = int(update.message.text)
            if cap < 0:
                raise ValueError
            set_setting(chat.id, 'joincap', str(cap))
            await update.message.reply_text(f"✅ Join cap set to {cap} per minute.")
        except ValueError:
            await update.message.reply_text("❌ Invalid number. Please enter a non‑negative integer.")
        del user_states[key]
        await show_protection_menu(update, context, chat.id, user.id)

    elif action == 'set_mutetime':
        try:
            minutes = int(update.message.text)
            if minutes <= 0:
                raise ValueError
            set_setting(chat.id, 'mutetime', str(minutes))
            await update.message.reply_text(f"✅ Default mute time set to {minutes} minutes.")
        except ValueError:
            await update.message.reply_text("❌ Invalid number. Please enter a positive integer.")
        del user_states[key]
        await show_protection_menu(update, context, chat.id, user.id)

    elif action == 'set_captchatime':
        try:
            seconds = int(update.message.text)
            if seconds <= 0:
                raise ValueError
            set_setting(chat.id, 'captchatime', str(seconds))
            await update.message.reply_text(f"✅ CAPTCHA timeout set to {seconds} seconds.")
        except ValueError:
            await update.message.reply_text("❌ Invalid number. Please enter a positive integer.")
        del user_states[key]
        await show_protection_menu(update, context, chat.id, user.id)

    else:
        # Unknown state, clear it
        del user_states[key]
        await update.message.reply_text("❌ Unknown action. Configuration cancelled.")

async def show_welcome_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int):
    """Helper to show welcome menu after input."""
    # Send a new message with the welcome menu
    # First get current welcome info
    cursor.execute("SELECT text, image, video FROM welcome WHERE chat_id=?", (chat_id,))
    row = cursor.fetchone()
    text_status = "✅ Set" if row and row[0] else "❌ Not set"
    image_status = "✅ Set" if row and row[1] else "❌ Not set"
    video_status = "✅ Set" if row and row[2] else "❌ Not set"

    info = f"**Welcome Settings**\n\nText: {text_status}\nImage: {image_status}\nVideo: {video_status}"
    keyboard = [
        [InlineKeyboardButton("✏️ Set Text", callback_data="set_welcome_text")],
        [InlineKeyboardButton("🖼️ Set Image", callback_data="set_welcome_image")],
        [InlineKeyboardButton("🎥 Set Video", callback_data="set_welcome_video")],
        [InlineKeyboardButton("❌ Remove Text", callback_data="remove_welcome_text")],
        [InlineKeyboardButton("❌ Remove Image", callback_data="remove_welcome_image")],
        [InlineKeyboardButton("❌ Remove Video", callback_data="remove_welcome_video")],
        [InlineKeyboardButton("🔙 Back", callback_data="config")]
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=info,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

async def show_filters_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int):
    cursor.execute("SELECT word, reply FROM filters WHERE chat_id=?", (chat_id,))
    filters = cursor.fetchall()
    if filters:
        filter_text = "**Current Filters:**\n"
        for word, reply in filters:
            filter_text += f"• `{word}` → {reply}\n"
    else:
        filter_text = "No filters set."

    keyboard = [
        [InlineKeyboardButton("➕ Add Filter", callback_data="add_filter")],
    ]
    for word, _ in filters:
        keyboard.append([InlineKeyboardButton(f"❌ Delete '{word}'", callback_data=f"delete_filter_{word}")])
    if filters:
        keyboard.append([InlineKeyboardButton("🗑️ Delete All", callback_data="delete_all_filters")])
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="config")])

    await context.bot.send_message(
        chat_id=chat_id,
        text=filter_text,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

async def show_protection_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int):
    antispam = get_setting(chat_id, 'antispam')
    antilink = get_setting(chat_id, 'antilink')
    antibot = get_setting(chat_id, 'antibot')
    captcha_enabled = get_setting(chat_id, 'captcha')
    joincap = get_setting(chat_id, 'joincap')
    mutetime = get_setting(chat_id, 'mutetime')
    captchatime = get_setting(chat_id, 'captchatime')

    info = (
        f"**Protection Settings**\n\n"
        f"🛡️ Anti‑spam master: `{antispam}`\n"
        f"🔗 Anti‑link: `{antilink}`\n"
        f"🤖 Anti‑bot: `{antibot}`\n"
        f"🧩 CAPTCHA: `{captcha_enabled}`\n"
        f"👥 Join cap: `{joincap}` per minute\n"
        f"⏱️ Mute time: `{mutetime}` minutes\n"
        f"⏳ CAPTCHA time: `{captchatime}` seconds"
    )

    keyboard = [
        [InlineKeyboardButton(f"🛡️ Anti‑spam: {antispam}", callback_data="toggle_antispam")],
        [InlineKeyboardButton(f"🔗 Anti‑link: {antilink}", callback_data="toggle_antilink")],
        [InlineKeyboardButton(f"🤖 Anti‑bot: {antibot}", callback_data="toggle_antibot")],
        [InlineKeyboardButton(f"🧩 CAPTCHA: {captcha_enabled}", callback_data="toggle_captcha")],
        [InlineKeyboardButton(f"👥 Join cap: {joincap}", callback_data="set_joincap")],
        [InlineKeyboardButton(f"⏱️ Mute time: {mutetime}", callback_data="set_mutetime")],
        [InlineKeyboardButton(f"⏳ CAPTCHA time: {captchatime}", callback_data="set_captchatime")],
        [InlineKeyboardButton("🔙 Back", callback_data="config")]
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=info,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

# ---------------- MAIN ----------------

def main():
    app = ApplicationBuilder().token(TOKEN).build()

    # Command handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("ban", ban))
    app.add_handler(CommandHandler("unban", unban))
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))
    app.add_handler(CommandHandler("warn", warn))
    app.add_handler(CommandHandler("warns", warns))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("tagall", tagall))
    app.add_handler(CommandHandler("filter", filter_add))
    app.add_handler(CommandHandler("removefilter", remove_filter))
    app.add_handler(CommandHandler("delfilters", delete_filters))
    app.add_handler(CommandHandler("setwelcome", set_welcome))
    app.add_handler(CommandHandler("setwelcomeimage", set_welcome_image))
    app.add_handler(CommandHandler("setwelcomevideo", set_welcome_video))
    app.add_handler(CommandHandler("removewelcometext", remove_welcome_text))
    app.add_handler(CommandHandler("removewelcomeimage", remove_welcome_image))
    app.add_handler(CommandHandler("removewelcomevideo", remove_welcome_video))
    app.add_handler(CommandHandler("testcaptcha", test_captcha))
    app.add_handler(CommandHandler("invite", invite))
    app.add_handler(CommandHandler("leaderboard", leaderboard))
    app.add_handler(CommandHandler("resetleaderboard", reset_leaderboard))
    app.add_handler(CommandHandler("debuginvite", debug_invite))
    app.add_handler(CommandHandler("testjoin", test_join))

    # Anti‑spam setting commands
    app.add_handler(CommandHandler("antispam", antispam))
    app.add_handler(CommandHandler("antilink", antilink))
    app.add_handler(CommandHandler("antibot", antibot))
    app.add_handler(CommandHandler("joincap", joincap))
    app.add_handler(CommandHandler("mutetime", mutetime))
    app.add_handler(CommandHandler("captchatime", captchatime))
    app.add_handler(CommandHandler("settings", show_settings))

    # Message handlers – order matters: config input first, then new members, filters, user store
    app.add_handler(MessageHandler(filters.ALL, handle_config_input))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, new_member))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, filter_check))
    app.add_handler(MessageHandler(filters.ALL, store_user))

    # Callback query handlers
    app.add_handler(CallbackQueryHandler(help_button, pattern="^help$"))
    app.add_handler(CallbackQueryHandler(config_callback, pattern="^(config|config_welcome|config_filters|config_protection|set_welcome_text|set_welcome_image|set_welcome_video|remove_welcome_text|remove_welcome_image|remove_welcome_video|add_filter|delete_filter_|delete_all_filters|toggle_antispam|toggle_antilink|toggle_antibot|toggle_captcha|set_joincap|set_mutetime|set_captchatime)$"))
    app.add_handler(CallbackQueryHandler(report_callback, pattern="^report_"))
    app.add_handler(CallbackQueryHandler(captcha_button, pattern="^cap_"))

    # Chat member handler for tracking invites
    app.add_handler(ChatMemberHandler(track_join, ChatMemberHandler.CHAT_MEMBER))

    logger.info("Bot started. Press Ctrl+C to stop.")
    app.run_polling()

if __name__ == "__main__":
    main()